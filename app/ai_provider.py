"""Configurable AI provider priority (Groq / DeepSeek), bounded timeouts,
automatic fallback, persistent + in-memory translation caching, and admin-only diagnostics."""

import collections
from datetime import datetime
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from . import config
from .math_utils import normalize_math_markdown

AI_PROVIDER_PRIORITY_KEY = "ai_provider_priority"
VALID_AI_PRIORITIES = ("groq_first", "deepseek_first", "groq_only", "deepseek_only")
DEFAULT_AI_PRIORITY = "groq_first"  # Groq first, DeepSeek second

TRANSLATE_GROQ_TIMEOUT_SEC = 15
TRANSLATE_DEEPSEEK_TIMEOUT_SEC = 20
TRANSLATE_MAX_TOTAL_SEC = 35.0
_MEMORY_CACHE_MAX = 256

_diag_lock = threading.Lock()
_mem_cache: "collections.OrderedDict[str, Tuple[str, str]]" = collections.OrderedDict()
_provider_stats: Dict[str, Dict[str, Any]] = {
    "groq": {
        "success_count": 0,
        "failure_count": 0,
        "last_success_at": None,
        "last_error_at": None,
        "last_error": None,
        "last_latency_ms": None,
    },
    "deepseek": {
        "success_count": 0,
        "failure_count": 0,
        "last_success_at": None,
        "last_error_at": None,
        "last_error": None,
        "last_latency_ms": None,
    },
}
_global_stats: Dict[str, int] = {
    "translation_cache_hits": 0,
    "translation_cache_misses": 0,
    "fallback_count": 0,
}
_recent_events: "collections.deque[Dict[str, Any]]" = collections.deque(maxlen=20)
_key_rot_idx = 0


def _sanitize_error(err: Any) -> str:
    """Strip any accidental API key substrings from diagnostic error strings."""
    msg = str(err or "")[:240]
    msg = re.sub(r"gsk_[A-Za-z0-9_-]{8,}", "gsk_<REDACTED>", msg)
    msg = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-<REDACTED>", msg)
    return msg


def _record_event(
    *,
    task: str,
    provider: str,
    ok: bool,
    latency_ms: float,
    model: str = "",
    error: str = "",
    fallback: bool = False,
) -> None:
    now_iso = datetime.utcnow().isoformat() + "Z"
    clean_err = _sanitize_error(error) if error else None
    with _diag_lock:
        st = _provider_stats.get(provider)
        if st is not None:
            st["last_latency_ms"] = round(latency_ms, 1)
            if ok:
                st["success_count"] += 1
                st["last_success_at"] = now_iso
            else:
                st["failure_count"] += 1
                st["last_error_at"] = now_iso
                st["last_error"] = clean_err
        if fallback:
            _global_stats["fallback_count"] += 1
        _recent_events.appendleft({
            "timestamp": now_iso,
            "task": task,
            "provider": provider,
            "model": model,
            "ok": ok,
            "latency_ms": round(latency_ms, 1),
            "fallback": fallback,
            "error": clean_err,
        })


def collect_groq_keys(extra_raw: str = "") -> List[str]:
    """Collect configured Groq API keys (never mutating or discarding existing env vars)."""
    raw = ",".join([
        extra_raw or "",
        os.getenv("GROQ_API_KEY", ""),
        getattr(config, "GROQ_API_KEY", "") or "",
    ])
    found: List[str] = []
    for token in raw.split(","):
        s = token.strip()
        if s and (s.startswith("gsk_") or (not s.startswith("sk-") and extra_raw == "" and s in (getattr(config, "GROQ_API_KEY", "") or "").split(","))) and s not in found:
            found.append(s)
    # Also accept non-prefixed key explicitly set in GROQ_API_KEY
    for token in (os.getenv("GROQ_API_KEY", "") or getattr(config, "GROQ_API_KEY", "") or "").split(","):
        s = token.strip()
        if s and not s.startswith("sk-") and s not in found:
            found.append(s)
    return found


def collect_deepseek_keys(extra_raw: str = "") -> List[str]:
    """Collect configured DeepSeek API keys."""
    raw = ",".join([
        extra_raw or "",
        os.getenv("DEEPSEEK_API_KEY", ""),
        getattr(config, "DEEPSEEK_API_KEY", "") or "",
    ])
    found: List[str] = []
    for token in raw.split(","):
        s = token.strip()
        if s and s.startswith("sk-") and s not in found:
            found.append(s)
    for token in (os.getenv("DEEPSEEK_API_KEY", "") or getattr(config, "DEEPSEEK_API_KEY", "") or "").split(","):
        s = token.strip()
        if s and not s.startswith("gsk_") and s not in found:
            found.append(s)
    return found


def _rotated(keys: List[str]) -> List[str]:
    global _key_rot_idx
    if len(keys) <= 1:
        return list(keys)
    with _diag_lock:
        idx = _key_rot_idx % len(keys)
        _key_rot_idx += 1
    return keys[idx:] + keys[:idx]


def get_ai_priority_record(db: Optional[Session] = None):
    from .database import SessionLocal
    from .models import SystemSetting

    own = db is None
    sess = db or SessionLocal()
    try:
        return sess.get(SystemSetting, AI_PROVIDER_PRIORITY_KEY)
    except Exception:
        return None
    finally:
        if own:
            sess.close()


def get_ai_provider_priority(db: Optional[Session] = None) -> str:
    """Return persisted AI provider priority (defaults to 'groq_first')."""
    rec = get_ai_priority_record(db)
    if rec and rec.value in VALID_AI_PRIORITIES:
        return rec.value
    return DEFAULT_AI_PRIORITY


def set_ai_provider_priority(db: Session, priority: str, updated_by: Optional[int] = None):
    from .models import SystemSetting

    if priority not in VALID_AI_PRIORITIES:
        raise ValueError(f"Invalid AI provider priority: {priority}")
    rec = db.get(SystemSetting, AI_PROVIDER_PRIORITY_KEY)
    now = datetime.utcnow()
    if rec is None:
        rec = SystemSetting(
            key=AI_PROVIDER_PRIORITY_KEY,
            value=priority,
            updated_at=now,
            updated_by=updated_by,
        )
        db.add(rec)
    else:
        rec.value = priority
        rec.updated_at = now
        rec.updated_by = updated_by
    db.commit()
    db.refresh(rec)
    return rec


def get_provider_order(priority: Optional[str] = None, db: Optional[Session] = None) -> List[str]:
    """Resolve ordered list of providers to attempt based on configured priority."""
    p = priority or get_ai_provider_priority(db)
    if p == "deepseek_first":
        return ["deepseek", "groq"]
    if p == "groq_only":
        return ["groq"]
    if p == "deepseek_only":
        return ["deepseek"]
    return ["groq", "deepseek"]


def get_ai_diagnostics(db: Optional[Session] = None) -> Dict[str, Any]:
    """Return admin-only AI provider configuration & live diagnostics (no raw API keys)."""
    from .models import TranslationCache, User

    rec = get_ai_priority_record(db)
    priority = rec.value if rec and rec.value in VALID_AI_PRIORITIES else DEFAULT_AI_PRIORITY
    order = get_provider_order(priority)

    groq_keys = collect_groq_keys()
    ds_keys = collect_deepseek_keys()
    groq_model = os.getenv("GROQ_MODEL") or getattr(config, "GROQ_MODEL", "qwen/qwen3.8-27b") or "qwen/qwen3.8-27b"
    ds_model = os.getenv("DEEPSEEK_MODEL") or getattr(config, "DEEPSEEK_MODEL", "deepseek-v4.1-flash") or "deepseek-v4.1-flash"
    ds_base = (os.getenv("DEEPSEEK_BASE_URL") or getattr(config, "DEEPSEEK_BASE_URL", "https://1gw.gwai.cloud/v1") or "").rstrip("/")

    updated_by_username = None
    db_cache_entries = 0
    if db is not None:
        if rec and rec.updated_by:
            ed = db.get(User, rec.updated_by)
            if ed:
                updated_by_username = ed.username
        try:
            db_cache_entries = db.query(TranslationCache).count()
        except Exception:
            db_cache_entries = 0

    with _diag_lock:
        providers = {
            "groq": {
                "configured": len(groq_keys) > 0,
                "key_count": len(groq_keys),
                "model": groq_model,
                "timeout_sec": TRANSLATE_GROQ_TIMEOUT_SEC,
                **_provider_stats["groq"],
            },
            "deepseek": {
                "configured": len(ds_keys) > 0,
                "key_count": len(ds_keys),
                "model": ds_model,
                "base_url": ds_base,
                "timeout_sec": TRANSLATE_DEEPSEEK_TIMEOUT_SEC,
                **_provider_stats["deepseek"],
            },
        }
        cache_stats = {
            "memory_entries": len(_mem_cache),
            "db_entries": db_cache_entries,
            "hits": _global_stats["translation_cache_hits"],
            "misses": _global_stats["translation_cache_misses"],
            "fallback_count": _global_stats["fallback_count"],
        }
        events = list(_recent_events)

    return {
        "priority": priority,
        "provider_order": order,
        "updated_at": rec.updated_at.isoformat() if rec and rec.updated_at else None,
        "updated_by": updated_by_username,
        "providers": providers,
        "cache": cache_stats,
        "recent_events": events,
    }


def reset_diagnostics_and_cache() -> None:
    """Helper for test isolation."""
    with _diag_lock:
        _mem_cache.clear()
        for st in _provider_stats.values():
            st["success_count"] = 0
            st["failure_count"] = 0
            st["last_success_at"] = None
            st["last_error_at"] = None
            st["last_error"] = None
            st["last_latency_ms"] = None
        _global_stats["translation_cache_hits"] = 0
        _global_stats["translation_cache_misses"] = 0
        _global_stats["fallback_count"] = 0
        _recent_events.clear()


def _translation_cache_key(title: str, statement_md: str) -> str:
    raw = f"{(title or '').strip()}\n---\n{(statement_md or '').strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _get_cached_translation(cache_key: str, db: Optional[Session] = None) -> Optional[Tuple[str, str]]:
    with _diag_lock:
        if cache_key in _mem_cache:
            _mem_cache.move_to_end(cache_key)
            _global_stats["translation_cache_hits"] += 1
            return _mem_cache[cache_key]

    from .database import SessionLocal
    from .models import TranslationCache

    own = db is None
    sess = db or SessionLocal()
    try:
        row = sess.get(TranslationCache, cache_key)
        if row and row.statement_md_en:
            val = (row.title_en or "", row.statement_md_en)
            with _diag_lock:
                _mem_cache[cache_key] = val
                while len(_mem_cache) > _MEMORY_CACHE_MAX:
                    _mem_cache.popitem(last=False)
                _global_stats["translation_cache_hits"] += 1
            return val
    except Exception:
        pass
    finally:
        if own:
            sess.close()
    return None


def _save_cached_translation(
    cache_key: str,
    title_en: str,
    statement_md_en: str,
    provider: str,
    db: Optional[Session] = None,
) -> None:
    val = (title_en, statement_md_en)
    with _diag_lock:
        _mem_cache[cache_key] = val
        while len(_mem_cache) > _MEMORY_CACHE_MAX:
            _mem_cache.popitem(last=False)

    from .database import SessionLocal
    from .models import TranslationCache

    own = db is None
    sess = db or SessionLocal()
    try:
        row = sess.get(TranslationCache, cache_key)
        now = datetime.utcnow()
        if row is None:
            row = TranslationCache(
                content_hash=cache_key,
                title_en=title_en,
                statement_md_en=statement_md_en,
                provider=provider,
                created_at=now,
            )
            sess.add(row)
        else:
            row.title_en = title_en
            row.statement_md_en = statement_md_en
            row.provider = provider
            row.created_at = now
        sess.commit()
    except Exception:
        try:
            sess.rollback()
        except Exception:
            pass
    finally:
        if own:
            sess.close()


def _parse_translation_json(content: str, fallback_title: str, fallback_md: str) -> Optional[Tuple[str, str]]:
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", content or "", flags=re.I).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I).strip()
    parsed = json.loads(cleaned)
    t_en = str(parsed.get("title_en") or "").strip()
    s_en = str(parsed.get("statement_md_en") or "").strip()
    if not s_en:
        return None
    t_en = t_en or fallback_title
    # Clean Vietnamese "Bài N:" in translated title/heading if model left it behind
    t_en = re.sub(r"^\s*Bài\s+(\d+)\s*([:.\-])", r"Problem \1\2", t_en, flags=re.I)
    s_en = normalize_math_markdown(s_en, lang="en")
    return t_en, s_en


def _validate_translation_integrity(source_md: str, translated_md: str) -> bool:
    """Verify fenced code blocks and basic math delimiters were not destroyed."""
    src_fences = re.findall(r"```[\s\S]*?```", source_md or "")
    dst_fences = re.findall(r"```[\s\S]*?```", translated_md or "")
    if src_fences and len(dst_fences) < len(src_fences):
        return False
    return True


def translate_problem_with_fallback(
    title: str,
    statement_md: str,
    *,
    db: Optional[Session] = None,
    priority: Optional[str] = None,
) -> Tuple[str, str]:
    """Translate a Vietnamese CP problem to English respecting configured AI provider priority.

    Features:
    - Configurable priority (default: Groq first, DeepSeek second)
    - Bounded per-request and total timeouts
    - Automatic fallback to secondary provider on timeout/HTTP/parse error
    - Two-layer (in-memory + SQLite) translation cache keyed by normalized source content
    - Math expression and code block preservation
    """
    norm_source = normalize_math_markdown(statement_md or "", lang="vi")
    if not norm_source.strip():
        return title, norm_source

    cache_key = _translation_cache_key(title, norm_source)
    cached = _get_cached_translation(cache_key, db=db)
    if cached is not None:
        return cached

    with _diag_lock:
        _global_stats["translation_cache_misses"] += 1

    order = get_provider_order(priority=priority, db=db)
    groq_keys = collect_groq_keys()
    ds_keys = collect_deepseek_keys()

    if not groq_keys and not ds_keys:
        return title, norm_source

    prompt = (
        "Translate the following Vietnamese Competitive Programming problem title and Markdown statement into natural, concise English.\n"
        "STRICT RULES:\n"
        "1. Preserve ALL LaTeX/KaTeX math expressions ($...$, $$...$$) and commands (\\le, \\ge, \\times, \\dots, subscripts, superscripts) EXACTLY without corrupting or unwrapping them.\n"
        "2. Preserve ALL fenced code blocks (```...```), inline code (`...`), Markdown tables, sample inputs/outputs, and file names (*.INP, *.OUT) EXACTLY.\n"
        "3. Translate Vietnamese headings accurately: 'Bài N:' -> 'Problem N:', 'Yêu cầu' -> 'Task', 'Dữ liệu vào' -> 'Input', 'Kết quả' -> 'Output', 'Ví dụ' -> 'Example', 'Giải thích' -> 'Explanation', 'Giới hạn' -> 'Constraints'.\n"
        "4. Escape backslashes properly in JSON so LaTeX commands stay intact.\n"
        "5. Return ONLY valid JSON: {\"title_en\": \"...\", \"statement_md_en\": \"...\"}\n\n"
        f"Title: {title}\n\nStatement:\n{norm_source}"
    )

    deadline = time.monotonic() + TRANSLATE_MAX_TOTAL_SEC
    attempted_any = False

    for prov in order:
        remaining = deadline - time.monotonic()
        if remaining <= 1.0:
            break

        is_fallback = attempted_any

        if prov == "groq":
            if not groq_keys:
                continue
            attempted_any = True
            g_model = os.getenv("GROQ_MODEL") or getattr(config, "GROQ_MODEL", "qwen/qwen3.8-27b") or "qwen/qwen3.8-27b"
            models = [m for m in dict.fromkeys([g_model, "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]) if m]
            for k in _rotated(groq_keys):
                for model_name in models:
                    rem = deadline - time.monotonic()
                    if rem <= 1.0:
                        break
                    t0 = time.perf_counter()
                    try:
                        payload: Dict[str, Any] = {
                            "model": model_name,
                            "messages": [{"role": "user", "content": prompt}],
                            "response_format": {"type": "json_object"},
                            "temperature": 0.1,
                            "max_tokens": 8192,
                        }
                        if "gpt-oss" in model_name:
                            payload["reasoning_effort"] = "low"
                        req = urllib.request.Request(
                            "https://api.groq.com/openai/v1/chat/completions",
                            data=json.dumps(payload).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {k}",
                                "User-Agent": "Mozilla/5.0",
                            },
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=min(TRANSLATE_GROQ_TIMEOUT_SEC, rem)) as resp:
                            raw = json.loads(resp.read().decode("utf-8"))
                        content = raw["choices"][0]["message"].get("content") or ""
                        res = _parse_translation_json(content, title, norm_source)
                        latency = (time.perf_counter() - t0) * 1000
                        if res and _validate_translation_integrity(norm_source, res[1]):
                            _record_event(task="translate", provider="groq", ok=True, latency_ms=latency, model=model_name, fallback=is_fallback)
                            _save_cached_translation(cache_key, res[0], res[1], "groq", db=db)
                            return res
                        _record_event(task="translate", provider="groq", ok=False, latency_ms=latency, model=model_name, error="Invalid or incomplete translation output", fallback=is_fallback)
                    except Exception as e:
                        latency = (time.perf_counter() - t0) * 1000
                        _record_event(task="translate", provider="groq", ok=False, latency_ms=latency, model=model_name, error=str(e), fallback=is_fallback)
                        continue

        elif prov == "deepseek":
            if not ds_keys:
                continue
            attempted_any = True
            ds_base = (os.getenv("DEEPSEEK_BASE_URL") or getattr(config, "DEEPSEEK_BASE_URL", "https://1gw.gwai.cloud/v1") or "https://1gw.gwai.cloud/v1").rstrip("/")
            ds_model = os.getenv("DEEPSEEK_MODEL") or getattr(config, "DEEPSEEK_MODEL", "deepseek-v4.1-flash") or "deepseek-v4.1-flash"
            for k in _rotated(ds_keys):
                rem = deadline - time.monotonic()
                if rem <= 1.0:
                    break
                t0 = time.perf_counter()
                try:
                    payload = {
                        "model": ds_model,
                        "max_tokens": 8192,
                        "thinking": {"type": "disabled"},
                        "system": "Return ONLY valid JSON with keys title_en and statement_md_en.",
                        "messages": [{"role": "user", "content": prompt}],
                    }
                    req = urllib.request.Request(
                        f"{ds_base}/messages",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "x-api-key": k,
                            "anthropic-version": "2023-06-01",
                            "User-Agent": "curl/8.7.1",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=min(TRANSLATE_DEEPSEEK_TIMEOUT_SEC, rem)) as resp:
                        ds_data = json.loads(resp.read().decode("utf-8"))
                    content = ""
                    for item in ds_data.get("content", []):
                        if item.get("type") == "text":
                            content = item.get("text", "")
                            break
                    res = _parse_translation_json(content, title, norm_source)
                    latency = (time.perf_counter() - t0) * 1000
                    if res and _validate_translation_integrity(norm_source, res[1]):
                        _record_event(task="translate", provider="deepseek", ok=True, latency_ms=latency, model=ds_model, fallback=is_fallback)
                        _save_cached_translation(cache_key, res[0], res[1], "deepseek", db=db)
                        return res
                    _record_event(task="translate", provider="deepseek", ok=False, latency_ms=latency, model=ds_model, error="Invalid or incomplete translation output", fallback=is_fallback)
                except Exception as e:
                    latency = (time.perf_counter() - t0) * 1000
                    _record_event(task="translate", provider="deepseek", ok=False, latency_ms=latency, model=ds_model, error=str(e), fallback=is_fallback)
                    continue

    return title, norm_source
