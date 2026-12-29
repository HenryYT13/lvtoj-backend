"""Multi-node Docker Judge pool with round-robin failover and temporary VPS fallback routing."""

from datetime import datetime
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy.orm import Session

from . import config

VPS_JUDGING_MODE_KEY = "vps_judging_mode"

_rr_lock = threading.Lock()
_rr_index = 0
_unhealthy_until: Dict[str, float] = {}
_UNHEALTHY_COOLDOWN_SEC = 30.0
_contestant_lock = threading.Lock()
_active_contestant_jobs = 0


def begin_contestant_judge() -> None:
    """Track an active contestant submission/sample run so background tasks yield priority."""
    global _active_contestant_jobs
    with _contestant_lock:
        _active_contestant_jobs += 1


def end_contestant_judge() -> None:
    global _active_contestant_jobs
    with _contestant_lock:
        _active_contestant_jobs = max(0, _active_contestant_jobs - 1)


def active_contestant_jobs() -> int:
    with _contestant_lock:
        return _active_contestant_jobs


def _parse_nodes_spec(raw: str, default_token: str) -> List[Dict[str, str]]:
    raw = (raw or "").strip()
    if not raw:
        return []

    nodes: List[Dict[str, str]] = []
    if raw.startswith("["):
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                for idx, item in enumerate(items, 1):
                    if isinstance(item, dict) and item.get("url"):
                        url = str(item["url"]).strip().rstrip("/")
                        tok = str(item.get("token") if item.get("token") is not None else default_token).strip()
                        name = str(item.get("name") or f"Node {idx}").strip()
                        if url:
                            nodes.append({"name": name, "url": url, "token": tok})
                return nodes
        except Exception:
            pass

    for idx, part in enumerate(raw.split(","), 1):
        part = part.strip()
        if not part:
            continue
        if "|" in part:
            url_part, tok_part = part.split("|", 1)
            url = url_part.strip().rstrip("/")
            tok = tok_part.strip()
        else:
            url = part.rstrip("/")
            tok = default_token
        if url:
            nodes.append({"name": f"Node {idx}", "url": url, "token": tok})
    return nodes


def get_judge_nodes() -> List[Dict[str, str]]:
    """Return configured home-server judge nodes, deduplicated by URL while preserving order."""
    default_tok = (getattr(config, "JUDGE_API_TOKEN", "") or "").strip()
    raw_nodes = getattr(config, "JUDGE_NODES", "") or ""
    raw_single = getattr(config, "JUDGE_SERVER_URL", "") or ""

    combined = _parse_nodes_spec(raw_nodes, default_tok) + _parse_nodes_spec(raw_single, default_tok)
    seen = set()
    out: List[Dict[str, str]] = []
    for node in combined:
        if node["url"] in seen:
            continue
        seen.add(node["url"])
        out.append({
            "name": f"Node {len(out) + 1}" if node["name"].startswith("Node ") else node["name"],
            "url": node["url"],
            "token": node["token"],
        })
    return out


def get_vps_judge_node() -> Optional[Dict[str, str]]:
    """Return configured temporary VPS isolated judge node, or None if not configured."""
    url = (getattr(config, "VPS_JUDGE_URL", "") or "").strip().rstrip("/")
    if not url:
        return None
    token = (getattr(config, "VPS_JUDGE_TOKEN", "") or "").strip()
    return {"name": "VPS Judge (Fallback)", "url": url, "token": token}


def get_vps_judging_mode_record(db: Optional[Session] = None):
    """Fetch the persisted SystemSetting row for vps_judging_mode."""
    from .database import SessionLocal
    from .models import SystemSetting

    own_session = db is None
    sess = db or SessionLocal()
    try:
        return sess.get(SystemSetting, VPS_JUDGING_MODE_KEY)
    except Exception:
        return None
    finally:
        if own_session:
            sess.close()


def is_vps_judging_mode(db: Optional[Session] = None) -> bool:
    """Return True if global VPS Judging Mode is enabled in the backend database."""
    rec = get_vps_judging_mode_record(db)
    if rec is None:
        return False
    return str(rec.value or "").strip().lower() in ("1", "true", "yes", "on")


def set_vps_judging_mode(db: Session, enabled: bool, updated_by: Optional[int] = None):
    """Persist the global VPS Judging Mode toggle in the backend database."""
    from .models import SystemSetting

    rec = db.get(SystemSetting, VPS_JUDGING_MODE_KEY)
    val = "true" if enabled else "false"
    now = datetime.utcnow()
    if rec is None:
        rec = SystemSetting(
            key=VPS_JUDGING_MODE_KEY,
            value=val,
            updated_at=now,
            updated_by=updated_by,
        )
        db.add(rec)
    else:
        rec.value = val
        rec.updated_at = now
        rec.updated_by = updated_by
    db.commit()
    db.refresh(rec)
    return rec


def get_active_judge_mode(db: Optional[Session] = None) -> str:
    """Return currently active judging mode: 'vps' or 'home'."""
    return "vps" if is_vps_judging_mode(db) else "home"


def has_active_judge_configured(db: Optional[Session] = None) -> bool:
    """Check whether the currently active judging target is configured."""
    if is_vps_judging_mode(db):
        return get_vps_judge_node() is not None
    return bool(get_judge_nodes())


def probe_vps_judge(timeout: float = 3.0) -> Dict[str, Any]:
    """Check live availability and queue/sandbox metrics of the VPS judge worker."""
    node = get_vps_judge_node()
    if not node:
        return {
            "configured": False,
            "available": False,
            "status": "not_configured",
            "latency_ms": None,
            "detail": "VPS_JUDGE_URL chưa được cấu hình trên máy chủ.",
            "active_jobs": 0,
            "queued_jobs": 0,
            "max_concurrent_jobs": 1,
            "max_queue_size": 0,
            "sandbox": None,
            "sandbox_ready": False,
            "languages": [],
            "compiler_versions": {},
            "limits": {},
        }

    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(f"{node['url']}/health", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            data = json.loads(resp.read().decode("utf-8"))
            sandbox_ready = bool(data.get("sandbox_ready", data.get("status") == "ok"))
            ok = data.get("status") == "ok" and sandbox_ready
            detail = (
                f"Sẵn sàng ({data.get('sandbox', 'isolated')})"
                if ok
                else f"Sandbox chưa sẵn sàng: {data.get('sandbox_detail') or data.get('status')}"
            )
            return {
                "configured": True,
                "available": ok,
                "status": "ok" if ok else "degraded",
                "latency_ms": latency_ms,
                "detail": detail,
                "active_jobs": int(data.get("active_jobs", 0)),
                "queued_jobs": int(data.get("queued_jobs", 0)),
                "max_concurrent_jobs": int(data.get("max_concurrent_jobs", 1)),
                "max_queue_size": int(data.get("max_queue_size", 0)),
                "sandbox": data.get("sandbox"),
                "sandbox_ready": sandbox_ready,
                "languages": data.get("languages") or [],
                "compiler_versions": data.get("compiler_versions") or {},
                "compiler_notes": data.get("compiler_notes") or {},
                "limits": data.get("limits") or {},
            }
    except Exception as e:
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "configured": True,
            "available": False,
            "status": "down",
            "latency_ms": latency_ms,
            "detail": f"Không kết nối được tới VPS Judge: {str(e)[:120]}",
            "active_jobs": 0,
            "queued_jobs": 0,
            "max_concurrent_jobs": 1,
            "max_queue_size": 0,
            "sandbox": None,
            "sandbox_ready": False,
            "languages": [],
            "compiler_versions": {},
            "compiler_notes": {},
            "limits": {},
        }


def probe_home_judges(timeout: float = 3.0) -> List[Dict[str, Any]]:
    """Check live availability of configured home-server Docker Judge nodes."""
    nodes = get_judge_nodes()
    results: List[Dict[str, Any]] = []
    for node in nodes:
        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(f"{node['url']}/health", method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                data = json.loads(resp.read().decode("utf-8"))
                ok = data.get("status") == "ok"
                results.append({
                    "name": node["name"],
                    "available": ok,
                    "status": "ok" if ok else "degraded",
                    "latency_ms": latency_ms,
                    "detail": f"HTTP {resp.status}",
                    "compiler_versions": data.get("compiler_versions") or {},
                })
        except Exception as e:
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            results.append({
                "name": node["name"],
                "available": False,
                "status": "down",
                "latency_ms": latency_ms,
                "detail": str(e)[:120],
                "compiler_versions": {},
            })
    return results


def _mark_unhealthy(url: str) -> None:
    with _rr_lock:
        _unhealthy_until[url] = time.monotonic() + _UNHEALTHY_COOLDOWN_SEC


def _mark_healthy(url: str) -> None:
    with _rr_lock:
        _unhealthy_until.pop(url, None)


def pick_nodes_round_robin() -> List[Dict[str, str]]:
    """Return configured home-server nodes rotated by round-robin index, prioritizing healthy nodes."""
    global _rr_index
    nodes = get_judge_nodes()
    if len(nodes) <= 1:
        return nodes
    now = time.monotonic()
    with _rr_lock:
        start = _rr_index % len(nodes)
        _rr_index += 1
        rotated = nodes[start:] + nodes[:start]
        healthy = [n for n in rotated if _unhealthy_until.get(n["url"], 0.0) <= now]
        unhealthy = [n for n in rotated if _unhealthy_until.get(n["url"], 0.0) > now]
    return healthy + unhealthy


def _call_vps_judge_http(
    path: str,
    payload: Optional[dict] = None,
    *,
    method: str = "POST",
    timeout: int = 120,
) -> dict:
    """Call the isolated VPS fallback judge worker."""
    node = get_vps_judge_node()
    if not node:
        raise HTTPException(
            503,
            detail={
                "code": "VPS_JUDGE_NOT_CONFIGURED",
                "message": "VPS Judging Mode đang bật nhưng máy chủ chấm bài VPS (VPS_JUDGE_URL) chưa được cấu hình.",
            },
        )

    headers: Dict[str, str] = {}
    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if node["token"]:
        headers["X-Judge-Token"] = node["token"]

    req = urllib.request.Request(
        f"{node['url']}{path}",
        data=data_bytes,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw_detail = e.read().decode("utf-8", errors="ignore")
        parsed_msg = raw_detail or e.reason
        try:
            parsed_json = json.loads(raw_detail)
            if isinstance(parsed_json, dict) and "detail" in parsed_json:
                d = parsed_json["detail"]
                parsed_msg = d.get("message", str(d)) if isinstance(d, dict) else str(d)
        except Exception:
            pass
        if e.code == 503:
            raise HTTPException(
                503,
                detail={
                    "code": "VPS_JUDGE_UNAVAILABLE",
                    "message": parsed_msg or "Máy chủ chấm bài VPS tạm thời không khả dụng hoặc đang quá tải.",
                },
            )
        raise HTTPException(
            502 if e.code >= 500 else e.code,
            f"Lỗi từ VPS Judge ({e.code}): {parsed_msg}",
        )
    except Exception:
        raise HTTPException(
            503,
            detail={
                "code": "VPS_JUDGE_UNAVAILABLE",
                "message": "VPS judge server is currently unavailable.",
            },
        )


def call_judge_http(
    path: str,
    payload: Optional[dict] = None,
    *,
    method: str = "POST",
    timeout: int = 60,
    db: Optional[Session] = None,
    mode: Optional[str] = None,
) -> dict:
    """Call the active judge target (VPS fallback or Home Docker Judge pool).

    The target mode is resolved once per request so toggling the mode never
    interrupts submissions already in flight.
    """
    resolved_mode = mode if mode in ("vps", "home") else get_active_judge_mode(db)
    if resolved_mode == "vps":
        eff_timeout = max(timeout, 120) if path == "/judge" else max(timeout, 60)
        return _call_vps_judge_http(path, payload, method=method, timeout=eff_timeout)

    nodes = pick_nodes_round_robin()
    if not nodes:
        raise HTTPException(
            501,
            detail={
                "code": "JUDGE_NOT_CONFIGURED",
                "message": "Máy chủ chấm bài Docker (JUDGE_SERVER_URL / JUDGE_NODES) chưa được cấu hình.",
            },
        )

    last_err: Optional[Exception] = None
    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None

    for node in nodes:
        headers = {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if node["token"]:
            headers["X-Judge-Token"] = node["token"]

        req = urllib.request.Request(
            f"{node['url']}{path}",
            data=data_bytes,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                _mark_healthy(node["url"])
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (502, 503, 504):
                _mark_unhealthy(node["url"])
                last_err = HTTPException(
                    502,
                    detail={
                        "code": "JUDGE_OFFLINE",
                        "message": "Judge server is temporarily unavailable.",
                    },
                )
                continue
            raise HTTPException(
                502 if e.code >= 500 else e.code,
                detail={
                    "code": "JUDGE_ERROR",
                    "message": "Judge server returned an error while processing the request.",
                },
            )
        except Exception:
            _mark_unhealthy(node["url"])
            last_err = HTTPException(
                502,
                detail={
                    "code": "JUDGE_OFFLINE",
                    "message": "Unable to reach the judge server. Please try again later.",
                },
            )
            continue

    if isinstance(last_err, HTTPException):
        raise last_err
    raise HTTPException(
        502,
        detail={
            "code": "JUDGE_OFFLINE",
            "message": "All judge nodes are currently unavailable.",
        },
    )


def get_judge_ws_candidates() -> List[Tuple[str, Dict[str, str], str]]:
    """Return list of (ws_url, headers, node_name) in round-robin order for interactive WebSocket."""
    out: List[Tuple[str, Dict[str, str], str]] = []
    for node in pick_nodes_round_robin():
        base = node["url"].rstrip("/")
        if base.startswith("https://"):
            ws_url = "wss://" + base[len("https://"):] + "/ws/run-interactive"
        elif base.startswith("http://"):
            ws_url = "ws://" + base[len("http://"):] + "/ws/run-interactive"
        else:
            ws_url = "ws://" + base + "/ws/run-interactive"
        headers = {"X-Judge-Token": node["token"]} if node["token"] else {}
        out.append((ws_url, headers, node["name"]))
    return out
