"""Multi-node Docker Judge pool with round-robin load balancing and automatic failover."""

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Tuple

from fastapi import HTTPException

from . import config

_rr_lock = threading.Lock()
_rr_index = 0
_unhealthy_until: Dict[str, float] = {}
_UNHEALTHY_COOLDOWN_SEC = 30.0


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
    """Return configured judge nodes, deduplicated by URL while preserving order."""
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
        out.append({"name": f"Node {len(out) + 1}" if node["name"].startswith("Node ") else node["name"], "url": node["url"], "token": node["token"]})
    return out


def _mark_unhealthy(url: str) -> None:
    with _rr_lock:
        _unhealthy_until[url] = time.monotonic() + _UNHEALTHY_COOLDOWN_SEC


def _mark_healthy(url: str) -> None:
    with _rr_lock:
        _unhealthy_until.pop(url, None)


def pick_nodes_round_robin() -> List[Dict[str, str]]:
    """Return configured nodes rotated by round-robin index, prioritizing healthy nodes."""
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


def call_judge_http(
    path: str,
    payload: Optional[dict] = None,
    *,
    method: str = "POST",
    timeout: int = 60,
) -> dict:
    """Call a Docker Judge HTTP endpoint across configured nodes with round-robin + failover."""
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
            detail = e.read().decode("utf-8", errors="ignore")
            if e.code in (502, 503, 504):
                _mark_unhealthy(node["url"])
                last_err = HTTPException(502, f"Lỗi từ Docker Judge {node['name']} ({e.code}): {detail or e.reason}")
                continue
            raise HTTPException(502 if e.code >= 500 else e.code, f"Lỗi từ Docker Judge {node['name']} ({e.code}): {detail or e.reason}")
        except Exception as e:
            _mark_unhealthy(node["url"])
            last_err = HTTPException(502, f"Không kết nối được tới Docker Judge {node['name']} ({node['url']}): {e}")
            continue

    if isinstance(last_err, HTTPException):
        raise last_err
    raise HTTPException(502, "Tất cả các node Docker Judge đều không khả dụng.")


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
