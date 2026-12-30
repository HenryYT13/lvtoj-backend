"""Verified Adaptive Test Case Generation Pipeline for LVT Judge.

Enforces the strict completion invariant:
  Default requested count = 40 (config.DEFAULT_TEST_COUNT).
  Successful generation = EXACTLY `requested_count` independently verified,
  distinct, constraint-valid test cases. Anything less is marked INCOMPLETE
  or FAILED — never silently reported as SUCCESS.

Architecture:
  Problem statement -> Constraints & spec extraction (validator, reference,
  brute-force, optional programmatic generator) -> Adaptive batch generation
  (5-10 tests/batch + sandboxed programmatic generator) -> Deduplication &
  sandboxed validation/execution per batch -> Persistent staging after every
  batch -> Exact coverage-preserving selection -> Atomic publication with
  contest staging & rollback history.
"""

from datetime import datetime, timedelta
import hashlib
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .ai_provider import get_provider_order
from .config import (
    DEEPSEEK_API_KEY as _DEFAULT_DEEPSEEK_API_KEY,
    DEEPSEEK_BASE_URL as _DEFAULT_DEEPSEEK_BASE_URL,
    DEEPSEEK_MODEL as _DEFAULT_DEEPSEEK_MODEL,
    DEFAULT_TEST_COUNT,
    GROQ_API_KEY as _DEFAULT_GROQ_API_KEY,
    GROQ_MODEL as _DEFAULT_GROQ_MODEL,
    MAX_TEST_COUNT,
    TESTGEN_BATCH_SIZE_MAX,
    TESTGEN_BATCH_SIZE_MIN,
    TESTGEN_MAX_ATTEMPTS,
    TESTGEN_MAX_BATCH_ROUNDS,
)
from .judge_pool import call_judge_http, has_active_judge_configured
from .models import (
    Problem,
    ProblemRevision,
    TestCase,
    TestGenerationJob,
    TestRepairRevision,
    VerifiedGeneratorRegistry,
)
from .pdf2md_service import strip_student_pii, validate_no_remaining_pii
from .subtask_service import compute_subtask_assignments, parse_subtasks_from_statement
from .test_integrity_service import (
    JudgeOfflineError,
    check_constraints_json,
    compare_outputs_exact,
    compute_problem_integrity_hash,
    has_official_active_or_finalized_contest,
    normalize_text,
    queue_targeted_rejudge_for_problem,
    run_batch_in_sandbox,
    validate_input_with_code,
)

_groq_key_idx = 0
_key_lock = threading.Lock()
_cache_lock = threading.Lock()
_SPEC_CACHE: Dict[str, Dict[str, Any]] = {}
_VALIDATION_CACHE: Dict[Tuple[str, str], Tuple[bool, str]] = {}
_MAX_SPEC_CACHE = 64
_MAX_VALIDATION_CACHE = 2048
POLICY_VERSION = "v3.1"
_PROVIDER_METRICS: Dict[str, Dict[str, Any]] = {}  # key -> {calls, successes, failures, total_ms, cooldown_until}


def _record_provider_metric(key: str, *, ok: bool, latency_ms: float, cooldown_sec: float = 0.0) -> None:
    with _cache_lock:
        m = _PROVIDER_METRICS.setdefault(
            key, {"calls": 0, "successes": 0, "failures": 0, "total_ms": 0.0, "cooldown_until": 0.0}
        )
        m["calls"] += 1
        m["total_ms"] += latency_ms
        if ok:
            m["successes"] += 1
            m["cooldown_until"] = 0.0
        else:
            m["failures"] += 1
            if cooldown_sec > 0:
                m["cooldown_until"] = time.time() + cooldown_sec


def _is_provider_cooled_down(key: str) -> bool:
    with _cache_lock:
        m = _PROVIDER_METRICS.get(key)
        if not m:
            return False
        return time.time() < m.get("cooldown_until", 0.0)


def _verification_key(job: TestGenerationJob) -> str:
    parts = [POLICY_VERSION, job.statement_md or "", job.constraints_json or "",
             job.validator_code or "", job.reference_solution_code or "", job.brute_solution_code or ""]
    return "testgen-evidence:" + hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def lookup_verified_generator(db: Session, statement_md: str) -> Optional[VerifiedGeneratorRegistry]:
    """Look up a persistent, verified generator for `statement_md` matching `POLICY_VERSION`."""
    cleaned = strip_student_pii(statement_md or "")
    s_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    reg = db.scalar(
        select(VerifiedGeneratorRegistry).where(
            VerifiedGeneratorRegistry.statement_hash == s_hash,
            VerifiedGeneratorRegistry.is_verified.is_(True),
            VerifiedGeneratorRegistry.policy_version == POLICY_VERSION,
        )
    )
    return reg


def promote_verified_generator(
    db: Session,
    job: TestGenerationJob,
    staged: List[Dict[str, Any]],
) -> Optional[VerifiedGeneratorRegistry]:
    """Promote a generator to the persistent registry ONLY after full pipeline verification."""
    if (
        not job.generator_code
        or not job.reference_solution_code
        or not job.brute_solution_code
        or not job.brute_verified
        or len(staged) != job.requested_count
        or not all(t.get("integrity_status") == "VERIFIED" for t in staged)
    ):
        return None

    s_hash = hashlib.sha256((job.statement_md or "").encode("utf-8")).hexdigest()
    c_hash = hashlib.sha256((job.constraints_json or "{}").encode("utf-8")).hexdigest()
    now = datetime.utcnow()

    existing = db.scalar(
        select(VerifiedGeneratorRegistry).where(VerifiedGeneratorRegistry.statement_hash == s_hash)
    )
    cats = {}
    for t in staged:
        c = t.get("category") or "random"
        cats[c] = cats.get(c, 0) + 1
    evidence = {
        "verified_count": len(staged),
        "brute_verified": bool(job.brute_verified),
        "sample_count": sum(1 for t in staged if t.get("is_sample")),
        "job_id": job.id,
    }

    if existing:
        existing.constraints_hash = c_hash
        existing.policy_version = POLICY_VERSION
        existing.version = (existing.version or 1) + 1
        existing.is_verified = True
        existing.constraints_json = job.constraints_json
        existing.generator_code = job.generator_code
        existing.validator_code = job.validator_code
        existing.reference_solution_code = job.reference_solution_code
        existing.brute_solution_code = job.brute_solution_code
        existing.coverage_metadata_json = json.dumps(cats, ensure_ascii=False)
        existing.verification_evidence_json = json.dumps(evidence, ensure_ascii=False)
        existing.updated_at = now
        db.commit()
        return existing

    reg = VerifiedGeneratorRegistry(
        statement_hash=s_hash,
        constraints_hash=c_hash,
        policy_version=POLICY_VERSION,
        version=1,
        provenance=f"job_{job.id}",
        is_verified=True,
        constraints_json=job.constraints_json,
        generator_code=job.generator_code,
        validator_code=job.validator_code,
        reference_solution_code=job.reference_solution_code,
        brute_solution_code=job.brute_solution_code,
        coverage_metadata_json=json.dumps(cats, ensure_ascii=False),
        verification_evidence_json=json.dumps(evidence, ensure_ascii=False),
        created_at=now,
        updated_at=now,
    )
    db.add(reg)
    db.commit()
    return reg

TEST_CATEGORIES = (
    "basic",
    "boundary",
    "special",
    "random",
    "max_constraint",
    "anti_greedy",
)


def _get_rotated_keys(keys: List[str]) -> List[str]:
    global _groq_key_idx
    if not keys:
        return []
    with _key_lock:
        start_idx = _groq_key_idx % len(keys)
        _groq_key_idx += 1
    return keys[start_idx:] + keys[:start_idx]


def _input_hash(inp: str) -> str:
    return hashlib.sha256(normalize_text(inp).encode("utf-8")).hexdigest()


def resolve_requested_test_count(
    count: Optional[int] = None,
    custom_prompt: Optional[str] = None,
) -> Tuple[int, bool]:
    """Single source of truth for requested test count.

    Returns `(resolved_count, explicit_override)`:
    - Defaults to `DEFAULT_TEST_COUNT` (40).
    - Preserves explicit administrator overrides (`count` passed explicitly or stated in `custom_prompt`).
    """
    explicit = False
    resolved = DEFAULT_TEST_COUNT

    if count is not None:
        resolved = max(1, min(int(count), MAX_TEST_COUNT))
        explicit = resolved != DEFAULT_TEST_COUNT

    if custom_prompt and custom_prompt.strip():
        m = re.search(r"(?:gen|tạo|sinh|lấy|làm|cho|yêu cầu)\s*(\d+)\s*test", custom_prompt, re.IGNORECASE)
        if not m:
            m = re.search(r"(\d+)\s*(?:bộ\s*)?test(?:case)?", custom_prompt, re.IGNORECASE)
        if m:
            try:
                extracted = int(m.group(1))
                if 1 <= extracted <= MAX_TEST_COUNT:
                    resolved = extracted
                    explicit = resolved != DEFAULT_TEST_COUNT
            except Exception:
                pass

    return resolved, explicit


def _recover_partial_tests_from_truncated_json(raw_text: str) -> Dict[str, Any]:
    """If an LLM response was truncated mid-array, safely recover only complete, valid
    JSON test objects appearing before the truncation point (never partial/broken inputs).
    """
    text = (raw_text or "").strip()
    if not text:
        return {}

    recovered: Dict[str, Any] = {}
    # Try recovering top-level string fields if present before truncation
    for field in ("validator_py", "solution_py", "brute_py", "generator_py"):
        m = re.search(rf'"{field}"\s*:\s*"((?:\\.|[^"\\])*)"', text)
        if m:
            try:
                recovered[field] = json.loads(f'"{m.group(1)}"')
            except Exception:
                pass

    m_tests = re.search(r'"(?:tests|inputs)"\s*:\s*\[', text)
    if not m_tests:
        return recovered

    pos = m_tests.end()
    n = len(text)
    items: List[Any] = []
    decoder = json.JSONDecoder(strict=False)
    while pos < n:
        while pos < n and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= n or text[pos] == "]":
            break
        try:
            obj, end_pos = decoder.raw_decode(text, pos)
            items.append(obj)
            pos = end_pos
        except Exception:
            break

    if items:
        recovered["tests"] = items
        recovered["_truncated_recovered"] = True
    return recovered


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    candidate_json = cleaned[start : end + 1] if (start != -1 and end != -1 and end > start) else cleaned

    for cand in (
        candidate_json,
        cleaned,
        re.sub(r"\\(?=[a-zA-Z])(?!(?:u[0-9a-fA-F]{4}|n|r|t))", r"\\\\", candidate_json),
    ):
        try:
            parsed = json.loads(cand, strict=False)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"tests": parsed}
        except Exception:
            continue

    partial = _recover_partial_tests_from_truncated_json(cleaned)
    return partial if partial else None


def _parse_bundle_from_text(raw_text: str) -> Dict[str, Any]:
    """Parse AI-generated test bundle (constraints, validator, reference, brute, generator, inputs).

    AI-supplied expected_output values are ONLY kept as untrusted sample hints when
    `is_sample=True` for cross-checking against the problem statement; non-sample
    expected outputs are NEVER trusted without sandboxed reference execution.
    """
    obj = _extract_json_object(raw_text) or {}
    raw_tests = obj.get("tests") or obj.get("inputs") or []
    if not isinstance(raw_tests, list):
        raw_tests = []

    parsed_inputs: List[Dict[str, Any]] = []
    seen_inputs = set()
    duplicates_in_bundle = 0
    for item in raw_tests:
        if isinstance(item, str):
            inp = item.replace("\r\n", "\n").strip()
            sample_hint = ""
            is_sample = False
            note = ""
            category = "basic"
            subtask = None
        elif isinstance(item, dict):
            inp = str(item.get("input_data", item.get("input", ""))).replace("\r\n", "\n").strip()
            sample_hint = str(
                item.get("sample_expected_output", item.get("expected_output", item.get("output", "")))
            ).replace("\r\n", "\n").strip()
            is_sample = bool(item.get("is_sample", False))
            note = str(item.get("note", "")).strip()
            cat_raw = str(item.get("category", "")).strip().lower()
            category = cat_raw if cat_raw in TEST_CATEGORIES else ("basic" if is_sample else "random")
            subtask = item.get("subtask")
            if subtask is not None:
                try:
                    subtask = int(subtask)
                except Exception:
                    subtask = None
        else:
            continue
        if not inp:
            continue
        norm_in = normalize_text(inp)
        if norm_in in seen_inputs:
            duplicates_in_bundle += 1
            continue
        seen_inputs.add(norm_in)
        parsed_inputs.append({
            "input_data": inp,
            "sample_hint_output": sample_hint if is_sample else "",
            "is_sample": is_sample,
            "note": note,
            "category": category,
            "subtask": subtask,
        })

    constraints = obj.get("constraints")
    constraints_json = json.dumps(constraints, ensure_ascii=False) if isinstance(constraints, dict) else None
    return {
        "constraints_json": constraints_json,
        "validator_py": str(obj.get("validator_py") or "").strip(),
        "solution_py": str(obj.get("solution_py") or obj.get("reference_solution_py") or "").strip(),
        "brute_py": str(obj.get("brute_py") or obj.get("brute_solution_py") or "").strip(),
        "generator_py": str(obj.get("generator_py") or "").strip(),
        "inputs": parsed_inputs,
        "duplicates_in_bundle": duplicates_in_bundle,
        "truncated_recovered": bool(obj.get("_truncated_recovered")),
    }


def _invoke_ai_text(
    prompt: str,
    *,
    api_key: Optional[str] = None,
    db: Optional[Session] = None,
    max_tokens: int = 8192,
) -> Optional[str]:
    """Call configured AI providers respecting Admin AI Provider Priority (Groq / DeepSeek fallback)."""
    key = api_key or os.getenv("DEEPSEEK_API_KEY") or os.getenv("GROQ_API_KEY") or _DEFAULT_DEEPSEEK_API_KEY or _DEFAULT_GROQ_API_KEY
    if not key:
        raise ValueError("Thiếu API key. Hãy cấu hình DEEPSEEK_API_KEY hoặc GROQ_API_KEY trên server.")

    def _collect_groq_keys():
        all_raw = f"{key or ''},{os.getenv('GROQ_API_KEY', '')},{os.getenv('DEEPSEEK_API_KEY', '')},{_DEFAULT_GROQ_API_KEY}"
        found = []
        for token in all_raw.split(","):
            s = token.strip()
            if s and s.startswith("gsk_") and s not in found:
                found.append(s)
        return found

    def _collect_deepseek_keys():
        all_raw = f"{key or ''},{os.getenv('DEEPSEEK_API_KEY', '')},{os.getenv('GROQ_API_KEY', '')},{_DEFAULT_DEEPSEEK_API_KEY}"
        found = []
        for token in all_raw.split(","):
            s = token.strip()
            if s and s.startswith("sk-") and s not in found:
                found.append(s)
        return found

    def _call_deepseek() -> Optional[str]:
        ds_keys = _get_rotated_keys(_collect_deepseek_keys())
        if not ds_keys:
            return None
        ds_base = os.getenv("DEEPSEEK_BASE_URL") or _DEFAULT_DEEPSEEK_BASE_URL or "https://1gw.gwai.cloud/v1"
        ds_url = ds_base.rstrip("/") + "/messages"
        ds_model = os.getenv("DEEPSEEK_MODEL") or _DEFAULT_DEEPSEEK_MODEL or "deepseek-v4.1-flash"
        for cur_ds_key in ds_keys:
            try:
                ds_payload = {
                    "model": ds_model,
                    "max_tokens": max_tokens,
                    "thinking": {"type": "disabled"},
                    "system": "Return ONLY a valid JSON object matching the requested schema.",
                    "messages": [{"role": "user", "content": prompt}],
                }
                ds_req = urllib.request.Request(
                    ds_url,
                    data=json.dumps(ds_payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "x-api-key": cur_ds_key,
                        "anthropic-version": "2023-06-01",
                        "User-Agent": "curl/8.7.1",
                    },
                )
                with urllib.request.urlopen(ds_req, timeout=90) as resp:
                    ds_data = json.loads(resp.read().decode("utf-8"))
                    for item in ds_data.get("content", []):
                        if item.get("type") == "text" and item.get("text", "").strip():
                            return item.get("text", "")
            except Exception:
                continue
        return None

    def _call_groq() -> Optional[str]:
        url = "https://api.groq.com/openai/v1/chat/completions"
        configured_model = os.getenv("GROQ_MODEL") or _DEFAULT_GROQ_MODEL or "qwen/qwen3.8-27b"
        candidates = []
        for m in [configured_model, "qwen/qwen3.8-27b", "openai/gpt-oss-20b", "openai/gpt-oss-120b"]:
            if m and m not in candidates:
                candidates.append(m)
        groq_keys = _get_rotated_keys(_collect_groq_keys())
        if not groq_keys:
            return None
        for current_key in groq_keys:
            for model_name in candidates:
                payload: Dict[str, Any] = {
                    "model": model_name,
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.25,
                    "max_tokens": max_tokens,
                }
                if "gpt-oss" in model_name:
                    payload["reasoning_effort"] = "low"
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {current_key}",
                        "User-Agent": "Mozilla/5.0",
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=75) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        choice = data["choices"][0]
                        text = choice.get("message", {}).get("content") or choice.get("message", {}).get("reasoning") or ""
                        if text.strip():
                            return text
                except Exception:
                    continue
        return None

    user_prefers_deepseek = bool(api_key and str(api_key).strip().startswith("sk-"))
    order = ["deepseek", "groq"] if user_prefers_deepseek else get_provider_order(db)

    for prov in order:
        raw = _call_deepseek() if prov == "deepseek" else _call_groq()
        if raw and raw.strip():
            return raw
    return None


def _run_programmatic_generator_in_sandbox(
    generator_py: str,
    *,
    needed: int,
    seed_offset: int = 1,
    subtasks: Optional[List[Dict[str, Any]]] = None,
    db: Optional[Session] = None,
) -> List[Dict[str, Any]]:
    """Run an AI-authored Python input generator inside the sandboxed judge worker
    (never on the host!) to programmatically synthesize diverse boundary, special,
    randomized, anti-greedy, and maximum-constraint test cases.
    """
    if not generator_py or not generator_py.strip() or needed <= 0:
        return []
    if not has_active_judge_configured(db):
        return []

    plan: List[Tuple[str, int, Optional[int]]] = []
    gen_count = min(max(needed + 4, 8), 48)
    for idx in range(gen_count):
        cat = TEST_CATEGORIES[idx % len(TEST_CATEGORIES)]
        plan.append((cat, seed_offset + idx, None))

    runner_code = (
        f"{generator_py}\n\n"
        "import json as _json, sys as _sys\n"
        "_plan = _json.loads(_sys.stdin.read())\n"
        "_out = []\n"
        "for _cat, _seed, _sub in _plan:\n"
        "    try:\n"
        "        _res = generate_case(_cat, _seed)\n"
        "        if isinstance(_res, str) and _res.strip():\n"
        "            _out.append({'input_data': _res.strip(), 'category': _cat, 'subtask': _sub, 'note': f'Programmatic {_cat} #{_seed}'})\n"
        "    except Exception:\n"
        "        pass\n"
        "print(_json.dumps(_out, ensure_ascii=False))\n"
    )
    split_budget = 15
    def run_plan(part):
        nonlocal split_budget
        if split_budget <= 0:
            return []
        split_budget -= 1
        try:
            res = call_judge_http(
                "/run",
                {"language": "python3", "source_code": runner_code,
                 "stdin": json.dumps(part), "time_limit_ms": 4000, "memory_limit_mb": 256},
                timeout=20, db=db,
            )
            if res.get("status") == "OK":
                parsed = json.loads(res.get("stdout") or "")
                if isinstance(parsed, list):
                    return parsed
        except (ValueError, RuntimeError, urllib.error.URLError):
            pass
        except Exception:
            # Existing sandbox client may raise HTTPException; do not crash the worker.
            return []
        if len(part) > 1:
            mid = len(part) // 2
            return run_plan(part[:mid]) + run_plan(part[mid:])
        return []

    out = []
    for item in run_plan(plan):
        if isinstance(item, dict) and str(item.get("input_data", "")).strip():
            out.append({
                "input_data": str(item["input_data"]).replace("\r\n", "\n").strip(),
                "sample_hint_output": "",
                "is_sample": False,
                "note": str(item.get("note", "")),
                "category": str(item.get("category", "random")),
                "subtask": item.get("subtask"),
            })
    return out


def _validate_inputs_batch_in_sandbox(
    *,
    validator_code: str,
    inputs: List[str],
    db: Optional[Session] = None,
) -> Tuple[List[Tuple[bool, str]], bool]:
    """Validate all candidate inputs in ONE batched /judge sandbox call instead of N /run spawns.
    Returns `(results_per_input, judge_offline)`. Uses `_VALIDATION_CACHE` by `(validator_hash, input_hash)`.
    """
    if not validator_code or not validator_code.strip() or not inputs:
        return [(True, "ok") for _ in inputs], False

    v_hash = hashlib.sha256(validator_code.encode("utf-8")).hexdigest()[:16]
    results: List[Optional[Tuple[bool, str]]] = [None] * len(inputs)
    uncached_indices: List[int] = []

    with _cache_lock:
        for i, inp in enumerate(inputs):
            key = (v_hash, _input_hash(inp))
            if key in _VALIDATION_CACHE:
                results[i] = _VALIDATION_CACHE[key]
            else:
                uncached_indices.append(i)

    if not uncached_indices:
        return [r if r is not None else (True, "ok") for r in results], False

    # Wrap validator_code to support BOTH `def validate(input_data)` and standalone `sys.stdin` scripts
    # in ONE batched /judge sandbox call.
    wrapper_code = (
        "import io as _io, sys as _sys\n"
        "_raw = _sys.stdin.read()\n"
        "_ns = {'__name__': '__main__'}\n"
        f"_vsrc = {json.dumps(validator_code)}\n"
        "try:\n"
        "    _sys.stdin = _io.StringIO(_raw)\n"
        "    exec(compile(_vsrc, '<validator>', 'exec'), _ns)\n"
        "    if 'validate' in _ns:\n"
        "        _r = _ns['validate'](_raw)\n"
        "        if isinstance(_r, tuple):\n"
        "            _ok, _msg = bool(_r[0]), str(_r[1] if len(_r) > 1 else '')\n"
        "        else:\n"
        "            _ok, _msg = bool(_r), ('ok' if _r else 'validation failed')\n"
        "        print('OK' if _ok else f'ERR:{_msg}')\n"
        "    else:\n"
        "        print('OK')\n"
        "except SystemExit as _se:\n"
        "    _code = _se.code if isinstance(_se.code, int) else (0 if _se.code is None else 1)\n"
        "    print('OK' if _code == 0 else f'ERR:exit {_code}')\n"
        "except Exception as _e:\n"
        "    print(f'ERR:{_e}')\n"
    )
    batch_payload = [
        {"id": idx + 1, "input_data": inputs[idx], "expected_output": "OK"}
        for idx in uncached_indices
    ]
    try:
        res = run_batch_in_sandbox(
            language="python3",
            source_code=wrapper_code,
            inputs=batch_payload,
            time_limit_ms=2000,
            memory_limit_mb=256,
            db=db,
            respect_contestant_priority=False,
        )
        if res.get("verdict") == "CE":
            err = (res.get("compile_output") or "validator syntax error")[:160]
            for idx in uncached_indices:
                results[idx] = (False, err)
        else:
            test_results = res.get("test_results") or []
            for idx, tr in zip(uncached_indices, test_results):
                out = (tr.get("output") or "").strip()
                if tr.get("verdict") == "AC" or out == "OK":
                    val_res = (True, "ok")
                elif out.startswith("ERR:"):
                    val_res = (False, out[4:].strip() or "validator rejected")
                else:
                    val_res = (False, (tr.get("stderr") or out or "validator rejected")[:160])
                results[idx] = val_res
                with _cache_lock:
                    if len(_VALIDATION_CACHE) >= _MAX_VALIDATION_CACHE:
                        _VALIDATION_CACHE.clear()
                    _VALIDATION_CACHE[(v_hash, _input_hash(inputs[idx]))] = val_res
    except JudgeOfflineError:
        return [(False, "Judge worker offline") for _ in inputs], True

    return [r if r is not None else (False, "validator no result") for r in results], False


def verify_and_build_generated_tests(
    bundle: Dict[str, Any],
    *,
    count: int = DEFAULT_TEST_COUNT,
    time_limit_ms: int = 2000,
    memory_limit_mb: int = 256,
    db: Optional[Session] = None,
    enforce_exact_count: bool = False,
    prior_brute_verified: bool = False,
) -> Dict[str, Any]:
    """Execute the deterministic sandbox verification pipeline on a candidate test bundle.

    Steps:
    1. Input validation (constraints_json + sandboxed validator_py): reject invalid/duplicate inputs.
    2. Reference execution (sandboxed solution_py): compute authoritative expected outputs.
    3. Independent verification (sandboxed brute_py + sample cross-check).
    4. Strict classification:
       - Only mark tests VERIFIED when input validation passed, reference executed cleanly,
         and independent verification succeeded without disagreement.
       - When `enforce_exact_count=True`, overall status is ONLY `VERIFIED` if
         `len(verified_tests) == count`!
    """
    raw_inputs: List[Dict[str, Any]] = list(bundle.get("inputs") or [])[: max(1, min(count * 2, MAX_TEST_COUNT * 2))]
    constraints_json = bundle.get("constraints_json")
    validator_py = (bundle.get("validator_py") or "").strip()
    solution_py = (bundle.get("solution_py") or "").strip()
    brute_py = (bundle.get("brute_py") or "").strip()
    generator_py = (bundle.get("generator_py") or "").strip()

    notes: List[str] = []
    rejection_diagnostics: List[Dict[str, Any]] = []
    rejected_count = 0
    duplicate_count = int(bundle.get("duplicates_in_bundle", 0))
    valid_inputs: List[Dict[str, Any]] = []
    seen_local = set()

    if not raw_inputs:
        return {
            "count": 0,
            "tests": [],
            "verification_status": "UNVERIFIED",
            "requires_admin_review": True,
            "rejected_count": 0,
            "duplicate_count": duplicate_count,
            "brute_verified": False,
            "fatal_reference_error": False,
            "judge_offline": False,
            "reference_solution_code": solution_py or None,
            "brute_solution_code": brute_py or None,
            "validator_code": validator_py or None,
            "generator_code": generator_py or None,
            "constraints_json": constraints_json,
            "verification_notes": ["No candidate test inputs were generated."],
        }

    # Step 1: Deduplicate + Validate candidate inputs (batched in 1 sandbox call!)
    judge_offline = False
    pre_valid: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_inputs, 1):
        inp = str(item.get("input_data", "")).replace("\r\n", "\n").strip()
        if not inp:
            rejected_count += 1
            continue
        ih = _input_hash(inp)
        if ih in seen_local:
            duplicate_count += 1
            continue
        seen_local.add(ih)

        ok_c, _, msg_c = check_constraints_json(constraints_json, inp)
        if not ok_c:
            rejected_count += 1
            notes.append(f"Rejected input #{idx}: {msg_c}")
            rejection_diagnostics.append({
                "stage": "constraints_json",
                "reason": msg_c,
                "failing_input": inp[:200],
                "category": item.get("category"),
                "note": item.get("note"),
            })
            continue
        pre_valid.append({**item, "input_data": inp})

    if validator_py and pre_valid and not judge_offline:
        val_results, judge_offline = _validate_inputs_batch_in_sandbox(
            validator_code=validator_py,
            inputs=[it["input_data"] for it in pre_valid],
            db=db,
        )
        if judge_offline:
            notes.append("Judge worker offline during input validation; inputs could not be sandbox-verified.")
        else:
            for idx, (item, (ok_v, msg_v)) in enumerate(zip(pre_valid, val_results), 1):
                if not ok_v:
                    rejected_count += 1
                    notes.append(f"Rejected input #{idx} (validator): {msg_v}")
                    rejection_diagnostics.append({
                        "stage": "validator_py",
                        "reason": msg_v,
                        "failing_input": item["input_data"][:200],
                        "category": item.get("category"),
                        "note": item.get("note"),
                    })
                else:
                    valid_inputs.append(item)
    else:
        valid_inputs = pre_valid

    if not valid_inputs:
        return {
            "count": 0,
            "tests": [],
            "verification_status": "INVALID",
            "requires_admin_review": True,
            "rejected_count": rejected_count,
            "duplicate_count": duplicate_count,
            "brute_verified": False,
            "fatal_reference_error": False,
            "judge_offline": judge_offline,
            "reference_solution_code": solution_py or None,
            "brute_solution_code": brute_py or None,
            "validator_code": validator_py or None,
            "generator_code": generator_py or None,
            "constraints_json": constraints_json,
            "verification_notes": notes or ["All generated inputs failed constraint validation."],
            "rejection_diagnostics": rejection_diagnostics,
        }

    # Step 2: Execute reference solution in sandbox (NEVER trust AI-provided outputs)
    ref_results: Dict[int, Dict[str, Any]] = {}
    fatal_ref_error = False
    if not solution_py:
        fatal_ref_error = True
        notes.append("No reference solution provided; expected outputs cannot be verified.")
    elif not judge_offline:
        try:
            batch = [
                {"id": i + 1, "input_data": item["input_data"], "expected_output": ""}
                for i, item in enumerate(valid_inputs)
            ]
            ref_res = run_batch_in_sandbox(
                language="python3",
                source_code=solution_py,
                inputs=batch,
                time_limit_ms=time_limit_ms,
                memory_limit_mb=memory_limit_mb,
                db=db,
                respect_contestant_priority=False,
            )
            if ref_res.get("verdict") == "CE":
                fatal_ref_error = True
                notes.append(f"Reference solution compile/syntax error: {(ref_res.get('compile_output') or '')[:200]}")
            else:
                for i, r in enumerate(ref_res.get("test_results") or []):
                    ref_results[i] = r
        except JudgeOfflineError:
            judge_offline = True
            notes.append("Judge worker offline; reference execution deferred and tests marked UNVERIFIED.")

    if ref_results and not any(r.get("verdict") not in ("TLE", "MLE", "RTE", "CE") for r in ref_results.values()):
        fatal_ref_error = True
        notes.append("Reference failed to execute on every valid input; repair required.")

    # Step 3: Complexity-aware differential verification with brute_py + circuit breaker
    brute_results: Dict[int, Dict[str, Any]] = {}
    brute_verified = False
    disagreement_indices = set()
    brute_domain: Dict[str, Any] = {}
    small_indices: List[int] = []
    agreed_indices = set()
    if constraints_json:
        try:
            c_obj = json.loads(constraints_json)
            if isinstance(c_obj, dict) and isinstance(c_obj.get("brute_domain"), dict):
                brute_domain = c_obj["brute_domain"]
        except Exception:
            pass

    if brute_py and ref_results and not judge_offline:
        b_hash = hashlib.sha256(brute_py.encode("utf-8")).hexdigest()[:16]
        small_indices = [
            i for i, item in enumerate(valid_inputs)
            if is_brute_eligible(item["input_data"], brute_domain=brute_domain, brute_hash=b_hash)[0]
        ]
        if small_indices:
            try:
                brute_batch = [
                    {"id": i + 1, "input_data": valid_inputs[i]["input_data"], "expected_output": ""}
                    for i in small_indices
                ]
                brute_res = run_batch_in_sandbox(
                    language="python3",
                    source_code=brute_py,
                    inputs=brute_batch,
                    time_limit_ms=min(max(time_limit_ms, 1000), 2500),
                    memory_limit_mb=memory_limit_mb,
                    db=db,
                    respect_contestant_priority=False,
                )
                if brute_res.get("verdict") != "CE":
                    for i, r in zip(small_indices, brute_res.get("test_results") or []):
                        brute_results[i] = r
                        if r.get("verdict") in ("TLE", "MLE"):
                            _trip_brute_breaker(b_hash, valid_inputs[i]["input_data"])
            except JudgeOfflineError:
                judge_offline = True
                notes.append("Judge worker offline during brute-force cross-check.")

        compared = 0
        agreed = 0
        for i in small_indices:
            rr = ref_results.get(i)
            br = brute_results.get(i)
            if not rr or not br:
                continue
            if rr.get("verdict") in ("TLE", "MLE", "RTE", "CE") or br.get("verdict") in ("TLE", "MLE", "RTE", "CE"):
                continue
            compared += 1
            if compare_outputs_exact(rr.get("output", ""), br.get("output", "")):
                agreed += 1
                agreed_indices.add(i)
            else:
                disagreement_indices.add(i)
                notes.append(
                    f"Reference vs brute-force disagreement on input #{i + 1}: "
                    f"ref={normalize_text(rr.get('output'))[:200]!r} vs brute={normalize_text(br.get('output'))[:200]!r}; "
                    f"input={valid_inputs[i]['input_data'][:500]!r}"
                )
        if compared > 0 and agreed == compared:
            brute_verified = True
        if disagreement_indices:
            fatal_ref_error = True

    # Step 4: Check sample consistency against reference output
    sample_mismatch = False
    for i, item in enumerate(valid_inputs):
        if item.get("is_sample") and item.get("sample_hint_output") and i in ref_results:
            rr = ref_results[i]
            if rr.get("verdict") not in ("TLE", "MLE", "RTE", "CE"):
                if not compare_outputs_exact(item["sample_hint_output"], rr.get("output", "")):
                    sample_mismatch = True
                    fatal_ref_error = True
                    notes.append(
                        f"Reference output differs from stated sample #{i + 1}: "
                        f"sample={normalize_text(item['sample_hint_output'])!r} vs ref={normalize_text(rr.get('output'))!r}"
                    )

    # Step 5: Assemble tests (never fabricate outputs)
    final_tests: List[Dict[str, Any]] = []
    verified_all = (
        bool(ref_results)
        and not judge_offline
        and not disagreement_indices
        and not sample_mismatch
        and not fatal_ref_error
        and (brute_verified or prior_brute_verified)
        and bool(brute_py)
    )

    for i, item in enumerate(valid_inputs):
        rr = ref_results.get(i)
        if rr and rr.get("verdict") not in ("TLE", "MLE", "RTE", "CE"):
            computed_out = normalize_text(rr.get("output", ""))
            if not computed_out:
                rejected_count += 1
                notes.append(f"Rejected input #{i + 1}: reference produced empty output.")
                continue
            if i in disagreement_indices:
                t_status = "UNVERIFIED"
                t_detail = "Reference and brute-force disagreed; requires admin review"
            elif verified_all and (i in agreed_indices or i not in small_indices):
                t_status = "VERIFIED"
                t_detail = ("Verified by sandboxed reference + brute-force" if i in agreed_indices
                            else "Reference output; solver pair independently cross-checked on eligible inputs (brute outside safe domain)")
            else:
                t_status = "UNVERIFIED"
                t_detail = "Verification incomplete; requires admin review"
            final_tests.append({
                "input_data": item["input_data"],
                "expected_output": computed_out,
                "sample_hint_output": item.get("sample_hint_output", ""),
                "is_sample": bool(item.get("is_sample", False)),
                "note": item.get("note", ""),
                "category": item.get("category", "random"),
                "subtask": item.get("subtask"),
                "integrity_status": t_status,
                "validation_detail": t_detail,
            })
        else:
            if judge_offline:
                final_tests.append({
                    "input_data": item["input_data"],
                    "expected_output": item.get("sample_hint_output", "") if item.get("is_sample") else "",
                    "is_sample": bool(item.get("is_sample", False)),
                    "note": item.get("note", ""),
                    "category": item.get("category", "random"),
                    "subtask": item.get("subtask"),
                    "integrity_status": "UNVERIFIED",
                    "validation_detail": "Judge offline — expected output pending sandboxed verification",
                })
            else:
                rejected_count += 1
                notes.append(f"Rejected input #{i + 1}: reference execution failed ({rr.get('verdict') if rr else 'NO_RESULT'}).")

    verified_only_cnt = sum(1 for t in final_tests if t["integrity_status"] == "VERIFIED")
    all_verified = bool(final_tests) and verified_only_cnt == len(final_tests)
    if enforce_exact_count and verified_only_cnt != count:
        all_verified = False
    overall_status = "VERIFIED" if all_verified else ("INVALID" if (not final_tests or fatal_ref_error) else "UNVERIFIED")

    return {
        "count": len(final_tests),
        "verified_count": verified_only_cnt,
        "tests": final_tests,
        "verification_status": overall_status,
        "requires_admin_review": not all_verified,
        "rejected_count": rejected_count,
        "duplicate_count": duplicate_count,
        "brute_verified": brute_verified,
        "fatal_reference_error": fatal_ref_error,
        "judge_offline": judge_offline,
        "reference_solution_code": solution_py or None,
        "brute_solution_code": brute_py or None,
        "validator_code": validator_py or None,
        "generator_code": generator_py or None,
        "constraints_json": constraints_json,
        "verification_notes": notes,
        "rejection_diagnostics": rejection_diagnostics,
    }


def select_exact_coverage_tests(
    verified_tests: List[Dict[str, Any]],
    target_count: int,
    subtasks: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """When more than `target_count` verified tests are available, select EXACTLY `target_count`
    while strictly preserving all samples and balancing across subtasks and test categories.
    """
    if len(verified_tests) <= target_count:
        selected = list(verified_tests)
    else:
        selected: List[Dict[str, Any]] = []
        used = set()

        # 1. Always preserve samples first
        for idx, t in enumerate(verified_tests):
            if t.get("is_sample") and len(selected) < target_count:
                selected.append(t)
                used.add(idx)

        # 2. Round-robin across categories so boundary/special/max_constraint/anti_greedy/random are all represented
        by_cat: Dict[str, List[int]] = {c: [] for c in TEST_CATEGORIES}
        other_indices: List[int] = []
        for idx, t in enumerate(verified_tests):
            if idx in used:
                continue
            cat = str(t.get("category") or "").lower()
            if cat in by_cat:
                by_cat[cat].append(idx)
            else:
                other_indices.append(idx)

        cat_order = ["boundary", "special", "max_constraint", "anti_greedy", "basic", "random"]
        while len(selected) < target_count:
            progressed = False
            for cat in cat_order:
                bucket = by_cat[cat]
                if bucket and len(selected) < target_count:
                    idx = bucket.pop(0)
                    selected.append(verified_tests[idx])
                    used.add(idx)
                    progressed = True
            if not progressed:
                break

        # 3. Fill any remaining slots in original order
        for idx in other_indices:
            if len(selected) >= target_count:
                break
            if idx not in used:
                selected.append(verified_tests[idx])
                used.add(idx)

    # Ensure clean subtask assignments across the exact selected count
    if subtasks and selected:
        assigns = compute_subtask_assignments(len(selected), subtasks)
        for idx, t in enumerate(selected):
            if t.get("subtask") is None:
                t["subtask"] = assigns[idx] if idx < len(assigns) else int(subtasks[-1].get("id", len(subtasks)))
    return selected[:target_count]


def _statement_table_samples(statement_md: str) -> List[Dict[str, Any]]:
    """Extract explicit Markdown input/output example tables (not model guesses)."""
    found = []
    in_table = False
    for line in statement_md.splitlines():
        if not line.strip().startswith("|"):
            in_table = False
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2:
            in_table = False
            continue
        a, b = (c.lower().strip("` ") for c in cells[:2])
        if (("input" in a or ".inp" in a or "dữ liệu vào" in a)
                and ("output" in b or ".out" in b or "kết quả" in b or "dữ liệu ra" in b)):
            in_table = True
            continue
        if not in_table or all(re.fullmatch(r"[: -]+", c or "-") for c in cells[:2]):
            continue
        def clean(cell):
            return html.unescape(re.sub(r"<br\s*/?>", "\n", cell, flags=re.I)).strip().strip("`").strip()
        inp, expected = map(clean, cells[:2])
        if inp and expected:
            found.append({"input_data": inp, "sample_hint_output": expected,
                          "note": "Statement table sample", "category": "basic", "is_sample": True})
    return found


def _build_initial_spec_prompt(statement_md: str, batch_size: int, custom_prompt: Optional[str]) -> str:
    extra = f"\nSPECIAL USER INSTRUCTION: {custom_prompt.strip()}" if custom_prompt and custom_prompt.strip() else ""
    return f"""You are a competitive programming test engineering expert.
Read the problem statement and return ONLY ONE valid JSON object with:
1. "constraints": Compact JSON object with:
   - "input_format": one of "single_value", "array", "multi_test", "multi_line_header", "matrix", "graph", "string", "custom".
   - "brute_domain": {{"max_n": <int>, "max_val": <int>, "max_tokens": <int>, "complexity": "O(N)"}} defining the safe small-input domain where `brute_py` runs in <0.5s.
   - Optional numeric bounds: "value_min", "value_max", "min_tokens", "max_tokens", "integers_only", "forbid_overflow_int64". ONLY set "array_first_token_is_count": true when `input_format == "array"` and the very first token is strictly the array length!
2. "validator_py": Strict Python 3 code defining `validate(input_data: str) -> tuple[bool, str]` checking format, counts, and bounds.
3. "solution_py": Optimal, fast Python 3 reference solution reading `sys.stdin` and writing `sys.stdout`.
4. "brute_py": Independent simple brute-force Python 3 solution reading `sys.stdin` and writing `sys.stdout` for small inputs.
5. "generator_py": REQUIRED Python 3 code defining `generate_case(category: str, seed: int) -> str` using `random.Random(seed)` that deterministically generates valid, distinct test inputs for ALL categories ("basic", "boundary", "special", "random", "max_constraint", "anti_greedy") so we can generate 40+ tests locally without extra AI calls.
6. "tests": The statement sample test(s) (`is_sample: true`, with `"sample_expected_output"` from the statement) plus up to {min(batch_size, 4)} key edge cases.

CRITICAL RULES:
- Return ONLY raw valid JSON without prose or markdown fences.
- Do NOT output 40 large arrays in JSON — put the generation logic in `generator_py`!
- Never duplicate test inputs or violate constraints.
- Every category must vary with seed, including boundary/special. Do not return fixed literals for all seeds.
- Include at least three distinct small valid inputs that the independent brute solver can execute, and copy stated examples exactly.
- Large cases must exercise genuine problem limits, not merely carry a max_constraint label. Avoid producing huge literal JSON in the initial response.
- DO NOT invent expected_output for non-sample tests — the sandbox executes `solution_py`.{extra}

PROBLEM STATEMENT:
---
{statement_md.strip()}
---

JSON SCHEMA:
{{
  "constraints": {{"min_tokens": 1, "forbid_overflow_int64": true}},
  "validator_py": "def validate(input_data):\\n    toks = input_data.split()\\n    assert len(toks) >= 1\\n    return True, 'ok'",
  "solution_py": "import sys\\n...",
  "brute_py": "import sys\\n...",
  "generator_py": "import random\\ndef generate_case(category, seed):\\n    rng = random.Random(seed)\\n    return '1\\\\n1'",
  "tests": [
    {{"input_data": "...", "is_sample": true, "sample_expected_output": "...", "category": "basic", "note": "Sample 1"}}
  ]
}}
"""


def _build_solution_repair_prompt(
    statement_md: str,
    *,
    solution_py: Optional[str],
    brute_py: Optional[str],
    disagreement_note: str,
) -> str:
    return f"""You are repairing a reference or brute-force solution after differential verification failed.
Analyze the problem statement, both solutions, and the exact failure/disagreement below, then return ONLY ONE valid JSON object containing the repaired `"solution_py"` and/or `"brute_py"`.

FAILURE / DISAGREEMENT DIAGNOSTIC:
{disagreement_note}

CURRENT solution_py:
```python
{solution_py or ""}
```

CURRENT brute_py:
```python
{brute_py or ""}
```

CRITICAL RULES:
- Re-read the problem statement carefully and determine which solution is mathematically wrong (or if both have edge-case bugs).
- Fix the buggy implementation(s) so they agree 100% on all valid inputs and match the statement samples.
- Return ONLY raw valid JSON: {{"solution_py": "...", "brute_py": "..."}}.

PROBLEM STATEMENT:
---
{statement_md.strip()}
---
"""


def _build_repair_prompt(
    statement_md: str,
    *,
    constraints_json: Optional[str],
    validator_py: Optional[str],
    generator_py: Optional[str],
    diagnostics: List[Dict[str, Any]],
) -> str:
    diag_json = json.dumps(diagnostics[:5], ensure_ascii=False, indent=2)
    return f"""You are repairing a test generation specification where generated candidates conflicted with the validator or constraints.
Analyze the rejection diagnostics below and return ONLY ONE valid JSON object containing ONLY the repaired fields ("constraints", "validator_py", "generator_py") needed to fix the inconsistency.

REJECTION DIAGNOSTICS:
{diag_json}

CURRENT CONSTRAINTS:
{constraints_json or "{}"}

CURRENT validator_py:
```python
{validator_py or ""}
```

CURRENT generator_py:
```python
{generator_py or ""}
```

CRITICAL RULES:
- NEVER weaken valid problem constraints merely to accept invalid candidates.
- Fix only the buggy component (e.g. if `array_first_token_is_count` was wrongly set on a multi-line header, remove it; if `generator_py` violated bounds, fix `generator_py`).
- Keep `generate_case(category, seed)` deterministic and `validate(input_data)` accurate.
- Return ONLY raw valid JSON.

PROBLEM STATEMENT:
---
{statement_md.strip()}
---
"""


def _build_completion_batch_prompt(
    statement_md: str,
    batch_size: int,
    missing_categories: List[str],
    existing_notes: List[str],
    custom_prompt: Optional[str],
) -> str:
    extra = f"\nSPECIAL USER INSTRUCTION: {custom_prompt.strip()}" if custom_prompt and custom_prompt.strip() else ""
    cat_hint = ", ".join(missing_categories) if missing_categories else "boundary, special, random, max_constraint, anti_greedy"
    existing_summary = "; ".join(existing_notes[-15:]) if existing_notes else "none"
    return f"""You are a competitive programming test engineer completing a test suite.
Generate EXACTLY {batch_size} NEW, STRICTLY DISTINCT, valid test input objects for the problem below.
Focus on underrepresented categories: {cat_hint}.
Avoid duplicating previously accepted cases ({existing_summary}).
Return ONLY raw valid JSON:
{{"tests": [{{"input_data": "...", "is_sample": false, "category": "boundary|special|random|max_constraint|anti_greedy|basic", "note": "short description"}}]}}

RULES:
- Every input must strictly satisfy ALL constraints in the problem statement.
- Every input must be distinct from all others.
- Do NOT include expected_output; the sandbox computes and verifies outputs automatically.{extra}

PROBLEM STATEMENT:
---
{statement_md.strip()}
---
"""


_BRUTE_BREAKER_CACHE: Dict[str, Tuple[int, int]] = {}  # brute_hash -> (min_tle_tokens, min_tle_abs_val)


def _parse_input_magnitude(input_data: str) -> Tuple[int, int]:
    """Return `(token_count, max_abs_int_value)` for complexity-aware brute-force gating."""
    toks = (input_data or "").split()
    max_val = 0
    for tok in toks[:512]:
        try:
            v = abs(int(tok))
            if v > max_val:
                max_val = v
        except ValueError:
            pass
    return len(toks), max_val


def is_brute_eligible(
    input_data: str,
    *,
    brute_domain: Optional[Dict[str, Any]] = None,
    brute_hash: Optional[str] = None,
) -> Tuple[bool, str]:
    """Complexity-aware brute-force eligibility check (replaces naive byte-length check).

    Prevents O(N) brute-force implementations from running on small-byte large-integer
    inputs such as N = 10^12, and enforces a per-brute-hash TLE/MLE circuit breaker.
    """
    toks, max_val = _parse_input_magnitude(input_data)
    dom = brute_domain or {}
    # Clamp AI-provided domain hints with independent safe upper bounds
    safe_max_tokens = min(int(dom.get("max_tokens") or 256), 1000)
    safe_max_val = min(int(dom.get("max_val") or dom.get("max_n") or 20_000), 500_000)

    if toks > safe_max_tokens:
        return False, f"tokens={toks} > max_tokens={safe_max_tokens}"
    if max_val > safe_max_val:
        return False, f"max_val={max_val} > max_val={safe_max_val}"

    if brute_hash:
        with _cache_lock:
            breaker = _BRUTE_BREAKER_CACHE.get(brute_hash)
        if breaker is not None:
            b_toks, b_val = breaker
            if toks >= b_toks and max_val >= b_val:
                return False, f"circuit_breaker(tokens>={b_toks}, max_val>={b_val})"

    return True, "eligible"


def _trip_brute_breaker(brute_hash: str, input_data: str) -> None:
    toks, max_val = _parse_input_magnitude(input_data)
    with _cache_lock:
        prev = _BRUTE_BREAKER_CACHE.get(brute_hash)
        if prev is None:
            _BRUTE_BREAKER_CACHE[brute_hash] = (toks, max_val)
        else:
            _BRUTE_BREAKER_CACHE[brute_hash] = (min(prev[0], toks), min(prev[1], max_val))
# Persistent Job Creation, Adaptive Execution, Resume, Recovery & Publishing
def _safe_json(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def serialize_testgen_job(job: TestGenerationJob, *, include_tests: bool = True) -> Dict[str, Any]:
    staged = [t for t in _safe_json(job.staged_tests_json, []) if t.get("integrity_status") == "VERIFIED"]
    notes = _safe_json(job.notes_json, [])
    subtasks = _safe_json(job.subtasks_json, [])
    is_success = job.status == "completed" and len(staged) == job.requested_count and all(
        t.get("integrity_status") == "VERIFIED" for t in staged
    )
    out: Dict[str, Any] = {
        "job_id": job.id,
        "problem_id": job.problem_id,
        "status": job.status,
        "current_phase": job.current_phase,
        "status_message": job.status_message,
        "requested_count": job.requested_count,
        "explicit_override": bool(job.explicit_override),
        "generated_candidates_count": job.generated_candidates_count,
        "verified_count": job.verified_count,
        "rejected_count": job.rejected_count,
        "duplicate_count": job.duplicate_count,
        "remaining_count": max(0, job.requested_count - job.verified_count),
        "batch_rounds_used": job.batch_rounds_used,
        "max_batch_rounds": job.max_batch_rounds,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "brute_verified": bool(job.brute_verified),
        "verification_status": "VERIFIED" if is_success else ("INVALID" if job.status == "failed" else "UNVERIFIED"),
        "requires_admin_review": not is_success,
        "can_resume": job.status in ("incomplete", "failed", "retry_wait"),
        "error_message": job.error_message,
        "subtasks": subtasks,
        "verification_notes": notes,
        "reference_solution_code": job.reference_solution_code,
        "brute_solution_code": job.brute_solution_code,
        "validator_code": job.validator_code,
        "generator_code": job.generator_code,
        "constraints_json": job.constraints_json,
        "published_at": job.published_at.isoformat() if job.published_at else None,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }
    if include_tests:
        out["count"] = len(staged)
        out["tests"] = staged
    return out


def create_or_get_testgen_job(
    db: Session,
    *,
    statement_md: str,
    count: Optional[int] = None,
    custom_prompt: Optional[str] = None,
    problem_id: Optional[int] = None,
    preserve_existing_tests: bool = False,
    requested_by: Optional[int] = None,
    max_batch_rounds: Optional[int] = None,
) -> TestGenerationJob:
    """Create a persistent TestGenerationJob (or return existing active deduplicated job)."""
    if not statement_md or not statement_md.strip():
        raise ValueError("Đề bài trống. Vui lòng nhập đề bài trước khi tạo test.")

    cleaned_md = strip_student_pii(statement_md)
    validate_no_remaining_pii(cleaned_md)

    req_count, explicit_override = resolve_requested_test_count(count, custom_prompt)
    stmt_hash = hashlib.sha256(cleaned_md.encode("utf-8")).hexdigest()[:16]
    dedupe_key = f"p{problem_id}:{stmt_hash}:{req_count}" if problem_id else f"draft:{stmt_hash}:{req_count}"

    existing = db.scalar(
        select(TestGenerationJob).where(
            TestGenerationJob.dedupe_key == dedupe_key,
            TestGenerationJob.status.in_(["pending", "running", "retry_wait"]),
        )
    )
    if existing:
        return existing

    # Seed staged tests with existing verified non-quarantined tests when completing an existing problem
    initial_staged: List[Dict[str, Any]] = []
    initial_hashes: List[str] = []
    init_ref = None
    init_brute = None
    init_val = None
    init_constraints = None
    if problem_id and preserve_existing_tests:
        p = db.get(Problem, problem_id)
        if p:
            init_ref = getattr(p, "reference_solution_code", None)
            init_brute = getattr(p, "brute_solution_code", None)
            init_val = getattr(p, "validator_code", None)
            init_constraints = getattr(p, "constraints_json", None)
            tcs = list(
                db.scalars(
                    select(TestCase)
                    .where(TestCase.problem_id == p.id)
                    .order_by(TestCase.order_index.asc(), TestCase.id.asc())
                ).all()
            )
            for tc in tcs:
                if getattr(tc, "is_quarantined", False):
                    continue
                if getattr(tc, "integrity_status", "") == "INVALID":
                    continue
                if not (tc.input_data or "").strip() or not (tc.expected_output or "").strip():
                    continue
                ih = _input_hash(tc.input_data)
                if ih in initial_hashes:
                    continue
                initial_hashes.append(ih)
                initial_staged.append({
                    "input_data": tc.input_data,
                    "expected_output": tc.expected_output,
                    "is_sample": bool(tc.is_sample),
                    "note": "Existing test awaiting re-verification",
                    "category": "basic" if tc.is_sample else "random",
                    "subtask": tc.subtask,
                    "integrity_status": "UNVERIFIED",
                    "validation_detail": "Existing input must be validated and its output recomputed",
                })

    subtasks = parse_subtasks_from_statement(cleaned_md)
    now = datetime.utcnow()
    job = TestGenerationJob(
        problem_id=problem_id,
        dedupe_key=dedupe_key,
        status="pending",
        current_phase="queued",
        status_message=f"Queued generation of {req_count} verified tests",
        requested_count=req_count,
        explicit_override=explicit_override,
        preserve_existing_tests=preserve_existing_tests,
        verified_count=0,
        remaining_count=req_count,
        max_batch_rounds=max_batch_rounds or TESTGEN_MAX_BATCH_ROUNDS,
        max_attempts=TESTGEN_MAX_ATTEMPTS,
        statement_md=cleaned_md,
        custom_prompt=custom_prompt,
        constraints_json=init_constraints,
        validator_code=init_val,
        reference_solution_code=init_ref,
        brute_solution_code=init_brute,
        subtasks_json=json.dumps(subtasks, ensure_ascii=False),
        staged_tests_json=json.dumps(initial_staged, ensure_ascii=False),
        seen_hashes_json=json.dumps([]),
        notes_json=json.dumps([]),
        requested_by=requested_by,
        created_at=now,
        updated_at=now,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def recover_interrupted_testgen_jobs(db: Session) -> int:
    """Recover `running` TestGenerationJobs interrupted by a backend restart,
    preserving all previously verified staged tests.
    """
    stuck = list(db.scalars(select(TestGenerationJob).where(TestGenerationJob.status == "running")).all())
    for j in stuck:
        j.status = "pending"
        j.next_retry_at = None
        j.current_phase = "resuming_after_restart"
        j.status_message = f"Resuming after restart ({j.verified_count}/{j.requested_count} verified)"
        j.updated_at = datetime.utcnow()
    if stuck:
        db.commit()
    return len(stuck)


def resume_testgen_job(db: Session, job_id: int, *, extra_rounds: int = 8) -> TestGenerationJob:
    """Re-enable an INCOMPLETE / FAILED / retry_wait generation job preserving all verified tests."""
    job = db.get(TestGenerationJob, job_id)
    if not job:
        raise ValueError(f"TestGenerationJob #{job_id} not found")
    if job.status == "completed":
        return job
    job.status = "pending"
    job.next_retry_at = None
    job.error_message = None
    job.max_batch_rounds = max(job.max_batch_rounds, job.batch_rounds_used + extra_rounds)
    job.max_attempts = max(job.max_attempts, job.attempts + 3)
    job.current_phase = "resumed"
    job.status_message = f"Resuming generation ({job.verified_count}/{job.requested_count} verified)"
    job.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(job)
    return job


def process_testgen_job(
    db: Session,
    job_id: int,
    *,
    api_key: Optional[str] = None,
    ai_caller: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Execute adaptive batch + programmatic test generation until `verified_count == requested_count`
    or bounded batch/retry limits are reached.

    Persists every verified test batch to SQLite immediately so restarts never lose progress.
    """
    job = db.get(TestGenerationJob, job_id)
    if not job:
        return {"status": "missing"}
    if job.status == "completed":
        return serialize_testgen_job(job)

    now = datetime.utcnow()
    job.status = "running"
    job.started_at = job.started_at or now
    job.attempts = (job.attempts or 0) + 1
    job.updated_at = now
    db.commit()

    saved = _safe_json(job.staged_tests_json, [])
    notes: List[str] = _safe_json(job.notes_json, [])
    evidence_key = _verification_key(job)
    # Old jobs (including preserved, merely labelled VERIFIED tests) must be rechecked.
    trusted = bool(job.brute_verified and evidence_key in notes)
    job.brute_verified = trusted
    staged = [t for t in saved if trusted and t.get("integrity_status") == "VERIFIED"]
    pending = [t for t in saved if t not in staged]
    seen_hashes: set[str] = {_input_hash(t["input_data"]) for t in staged}
    last_rejection_diags: List[Dict[str, Any]] = []
    official_samples = _statement_table_samples(job.statement_md)
    official_by_input = {_input_hash(t["input_data"]): t for t in official_samples}
    for t in official_samples:
        key = _input_hash(t["input_data"])
        if not any(_input_hash(old["input_data"]) == key and compare_outputs_exact(
                t["sample_hint_output"], old.get("expected_output", "")) for old in staged):
            pending.append(t)
    subtasks: List[Dict[str, Any]] = _safe_json(job.subtasks_json, []) or parse_subtasks_from_statement(job.statement_md)

    def _persist_progress(phase: str, msg: str, status_override: Optional[str] = None) -> None:
        job.current_phase = phase
        job.status_message = msg
        job.verified_count = len(staged)
        job.remaining_count = max(0, job.requested_count - len(staged))
        job.staged_tests_json = json.dumps(staged + [
            {**t, "integrity_status": "UNVERIFIED"} for t in pending
        ], ensure_ascii=False)
        job.seen_hashes_json = json.dumps(sorted(seen_hashes))
        tail = [str(n) for n in notes if not str(n).startswith("testgen-evidence:")][-79:]
        if job.brute_verified:
            tail.append(_verification_key(job))
        job.notes_json = json.dumps(tail, ensure_ascii=False)
        job.subtasks_json = json.dumps(subtasks, ensure_ascii=False)
        if status_override:
            job.status = status_override
        job.updated_at = datetime.utcnow()
        db.commit()

    def _call_ai(prompt_text: str) -> Optional[str]:
        if ai_caller is not None:
            return ai_caller(prompt_text)
        return _invoke_ai_text(prompt_text, api_key=api_key, db=db)

    def _ingest_candidates(candidates: List[Dict[str, Any]], bundle_meta: Dict[str, Any]) -> Tuple[int, bool, bool]:
        """Deduplicate, sandbox-verify, and append ONLY verified candidates to `staged`.
        Returns `(added_count, fatal_ref_error, judge_offline)`.
        """
        nonlocal staged, seen_hashes, notes, last_rejection_diags
        job.generated_candidates_count += len(candidates)
        job.duplicate_count += int(bundle_meta.get("duplicates_in_bundle", 0))

        fresh: List[Dict[str, Any]] = []
        for item in candidates:
            inp = str(item.get("input_data", "")).replace("\r\n", "\n").strip()
            if not inp:
                job.rejected_count += 1
                continue
            ih = _input_hash(inp)
            if ih in seen_hashes:
                job.duplicate_count += 1
                continue
            seen_hashes.add(ih)
            fresh.append({**item, "input_data": inp, **official_by_input.get(ih, {})})

        if not fresh:
            return 0, False, False

        sub_bundle = {
            "constraints_json": job.constraints_json,
            "validator_py": job.validator_code or "",
            "solution_py": job.reference_solution_code or "",
            "brute_py": job.brute_solution_code or "",
            "generator_py": job.generator_code or "",
            "inputs": fresh,
        }
        v_res = verify_and_build_generated_tests(
            sub_bundle,
            count=max(len(fresh), job.requested_count),
            db=db,
            enforce_exact_count=False,
            prior_brute_verified=bool(job.brute_verified),
        )
        if v_res.get("judge_offline"):
            # Persist newly supplied candidates for a bounded retry without another LLM call.
            pending_hashes = {_input_hash(t["input_data"]) for t in pending}
            pending.extend({**t, "integrity_status": "UNVERIFIED"} for t in fresh
                           if _input_hash(t["input_data"]) not in pending_hashes)
            for item in fresh:
                seen_hashes.discard(_input_hash(item["input_data"]))
        job.rejected_count += int(v_res.get("rejected_count", 0))
        job.duplicate_count += int(v_res.get("duplicate_count", 0))
        if v_res.get("fatal_reference_error"):
            job.brute_verified = False
            pending.extend(staged)
            staged.clear()
        elif v_res.get("brute_verified"):
            job.brute_verified = True
        notes.extend(v_res.get("verification_notes") or [])
        if v_res.get("rejection_diagnostics"):
            last_rejection_diags = v_res["rejection_diagnostics"]

        added = 0
        for t in v_res.get("tests") or []:
            if t.get("integrity_status") == "VERIFIED":
                staged.append(t)
                added += 1
            else:
                # Allow retry after independent evidence or a repaired component becomes available.
                seen_hashes.discard(_input_hash(t["input_data"]))
                if not v_res.get("judge_offline"):
                    job.rejected_count += 1
        return added, bool(v_res.get("fatal_reference_error")), bool(v_res.get("judge_offline"))

    sol_repair_attempts = 0
    max_sol_repair_attempts = 2

    def _try_solution_repair(disagreement_note: str) -> bool:
        nonlocal sol_repair_attempts
        if sol_repair_attempts >= max_sol_repair_attempts:
            return False
        sol_repair_attempts += 1
        _persist_progress(
            "repairing_components",
            f"Repairing conflicting reference/brute-force solution (attempt {sol_repair_attempts}/{max_sol_repair_attempts})...",
        )
        raw_rep = _call_ai(
            _build_solution_repair_prompt(
                job.statement_md,
                solution_py=job.reference_solution_code,
                brute_py=job.brute_solution_code,
                disagreement_note=disagreement_note,
            )
        )
        job.batch_rounds_used += 1
        if not raw_rep:
            return False
        rep = _parse_bundle_from_text(raw_rep)
        changed = False
        if rep.get("solution_py"):
            job.reference_solution_code = rep["solution_py"]
            changed = True
        if rep.get("brute_py"):
            job.brute_solution_code = rep["brute_py"]
            changed = True
        if changed:
            job.brute_verified = False
            db.commit()
            if staged:
                prev_inputs = [
                    {
                        "input_data": t["input_data"],
                        "is_sample": t.get("is_sample", False),
                        "category": t.get("category", "random"),
                        "note": t.get("note", ""),
                        "subtask": t.get("subtask"),
                    }
                    for t in staged
                ]
                pending.extend(prev_inputs)
                staged.clear()
            seen_hashes.clear()
            notes.append("Revalidating previously staged tests against repaired reference/brute-force solution.")
            _persist_progress("repairing_components", "Rechecking tests against repaired solutions.")
        return changed

    try:
        # Step 0: Persistent Verified Generator Registry lookup (0 AI requests on cache hit!)
        if not job.reference_solution_code and ai_caller is None:
            reg = lookup_verified_generator(db, job.statement_md)
            if reg is not None:
                job.constraints_json = reg.constraints_json
                job.validator_code = reg.validator_code
                job.reference_solution_code = reg.reference_solution_code
                job.brute_solution_code = reg.brute_solution_code
                job.generator_code = reg.generator_code
                job.brute_verified = bool(_safe_json(reg.verification_evidence_json, {}).get("brute_verified"))
                notes.append(f"Registry cache hit (v{reg.version}, policy={reg.policy_version}): generating locally with 0 AI calls.")
                _persist_progress("programmatic_gen", f"Verified generator cache hit (v{reg.version}). Generating locally...")

        # Step 1: Initial spec extraction + first batch (5-10 tests) if reference solution not yet extracted
        if not job.reference_solution_code or not job.brute_solution_code or (
            job.preserve_existing_tests and not job.generator_code and job.batch_rounds_used == 0
        ):
            job.brute_verified = False
            if staged:
                pending.extend(staged)
                staged.clear()
                seen_hashes.clear()
            init_batch = min(max(TESTGEN_BATCH_SIZE_MIN, min(job.requested_count, 8)), TESTGEN_BATCH_SIZE_MAX)
            _persist_progress("extracting_spec", f"Extracting constraints, validator, reference solution & initial {init_batch} tests...")
            raw_spec = _call_ai(_build_initial_spec_prompt(job.statement_md, init_batch, job.custom_prompt))
            job.batch_rounds_used += 1
            if not raw_spec:
                raise RuntimeError("AI provider unavailable during initial specification extraction")

            parsed = _parse_bundle_from_text(raw_spec)
            if parsed.get("truncated_recovered"):
                notes.append("Provider response was truncated; recovered complete valid test entries and continuing completion.")
            if parsed.get("constraints_json"):
                job.constraints_json = parsed["constraints_json"]
            if parsed.get("validator_py"):
                job.validator_code = parsed["validator_py"]
            if parsed.get("solution_py"):
                job.reference_solution_code = parsed["solution_py"]
            if parsed.get("brute_py"):
                job.brute_solution_code = parsed["brute_py"]
            if parsed.get("generator_py"):
                job.generator_code = parsed["generator_py"]
            db.commit()

            if not job.reference_solution_code:
                job.error_message = "AI did not return a reference solution; cannot verify expected outputs."
                _persist_progress("failed", job.error_message, status_override="failed")
                job.finished_at = datetime.utcnow()
                db.commit()
                return serialize_testgen_job(job)

            _, fatal_ref, judge_off = _ingest_candidates(parsed.get("inputs") or [], parsed)
            if fatal_ref:
                diag_note = "; ".join(notes[-3:]) or "Reference solution failed sandbox verification."
                if _try_solution_repair(diag_note):
                    for it in (parsed.get("inputs") or []):
                        seen_hashes.discard(_input_hash(str(it.get("input_data", ""))))
                    _, fatal_ref, judge_off = _ingest_candidates(parsed.get("inputs") or [], parsed)
                if fatal_ref:
                    job.error_message = diag_note
                    pending.extend(staged)
                    staged.clear()
                    _persist_progress("failed", job.error_message, status_override="failed")
                    job.finished_at = datetime.utcnow()
                    db.commit()
                    return serialize_testgen_job(job)
            if judge_off:
                raise JudgeOfflineError("Judge worker offline during test verification")

            _persist_progress(
                "generating_batch",
                f"Verified {len(staged)}/{job.requested_count}. Generating {max(0, job.requested_count - len(staged))} additional valid test(s)...",
            )

        def _recheck_pending():
            # Limit batches and check smaller inputs first for differential evidence.
            pending.sort(key=lambda t: len(t.get("input_data", "")))
            deferred = []
            while pending:
                part = pending[:max(1, min(20, job.requested_count))]
                inputs = [{**t, "sample_hint_output": t.get("sample_hint_output", "")} for t in part]
                _, fatal, offline = _ingest_candidates(inputs, {})
                if offline:
                    raise JudgeOfflineError("Judge unavailable while rechecking previous tests")
                if fatal:
                    if _try_solution_repair("; ".join(notes[-3:])):
                        for t in part:
                            seen_hashes.discard(_input_hash(t["input_data"]))
                        continue
                    pending.extend(staged)
                    staged.clear()
                    raise RuntimeError("Previous tests disagree with current solutions; cannot certify")
                del pending[:len(part)]
                if not job.brute_verified:
                    deferred.extend(part)
                    for t in part:
                        seen_hashes.discard(_input_hash(t["input_data"]))
            pending.extend(deferred)
            _persist_progress("validating_batch", f"Rechecked prior tests: {len(staged)} verified.")

        _recheck_pending()
        last_diag_sig: Optional[str] = None
        repair_attempts = 0
        max_repair_attempts = 2

        def _try_targeted_repair(diags: List[Dict[str, Any]]) -> bool:
            nonlocal repair_attempts, last_diag_sig
            if not diags or repair_attempts >= max_repair_attempts:
                return False
            sig = hashlib.sha256(json.dumps(diags[:3], sort_keys=True).encode("utf-8")).hexdigest()[:16]
            if sig == last_diag_sig:
                notes.append("Identical rejection diagnostics repeated; stopping repair loop.")
                return False
            last_diag_sig = sig
            repair_attempts += 1
            _persist_progress(
                "repairing_components",
                f"Repairing inconsistent generator/validator (attempt {repair_attempts}/{max_repair_attempts})...",
            )
            raw_rep = _call_ai(
                _build_repair_prompt(
                    job.statement_md,
                    constraints_json=job.constraints_json,
                    validator_py=job.validator_code,
                    generator_py=job.generator_code,
                    diagnostics=diags,
                )
            )
            job.batch_rounds_used += 1
            if not raw_rep:
                return False
            rep = _parse_bundle_from_text(raw_rep)
            old_key = _verification_key(job)
            changed = False
            if rep.get("constraints_json"):
                job.constraints_json = rep["constraints_json"]
                changed = True
            if rep.get("validator_py"):
                job.validator_code = rep["validator_py"]
                changed = True
            if rep.get("generator_py"):
                job.generator_code = rep["generator_py"]
                changed = True
            if changed:
                if old_key != _verification_key(job):
                    job.brute_verified = False
                    pending.extend(staged)
                    staged.clear()
                seen_hashes.clear()
                seen_hashes.update(_input_hash(t["input_data"]) for t in staged)
                _persist_progress("repairing_components", "Rechecking after generator/validator repair.")
                _recheck_pending()
            return changed

        # Step 2: Programmatic generator inside sandbox with local deterministic seed retries + targeted self-repair
        local_gen_round = 0
        while len(staged) < job.requested_count and job.generator_code and local_gen_round < 9:
            local_gen_round += 1
            needed = job.requested_count - len(staged)
            _persist_progress(
                "programmatic_gen",
                f"Verified {len(staged)}/{job.requested_count}. Running local programmatic generator (round {local_gen_round}) for {needed} test(s)...",
            )
            prog_candidates = _run_programmatic_generator_in_sandbox(
                job.generator_code,
                needed=max(needed, 16) if needed <= 8 else needed,
                seed_offset=1000 * job.attempts + 137 * local_gen_round + len(staged) + 1,
                subtasks=subtasks,
                db=db,
            )
            if not prog_candidates:
                if local_gen_round >= 3:
                    _try_targeted_repair([{"stage": "generator", "reason": "Generator returned no usable inputs; check sandbox output size and implementation."}])
                continue
            added_prog, fatal_ref, judge_off = _ingest_candidates(prog_candidates, {})
            if fatal_ref:
                diag_note = "; ".join(notes[-3:]) or "Reference verification failed on programmatic tests."
                if _try_solution_repair(diag_note):
                    for it in prog_candidates:
                        seen_hashes.discard(_input_hash(str(it.get("input_data", ""))))
                    added_prog, fatal_ref, judge_off = _ingest_candidates(prog_candidates, {})
                if fatal_ref:
                    job.error_message = diag_note
                    pending.extend(staged)
                    staged.clear()
                    _persist_progress("failed", job.error_message, status_override="failed")
                    job.finished_at = datetime.utcnow()
                    db.commit()
                    return serialize_testgen_job(job)
            if judge_off:
                raise JudgeOfflineError("Judge worker offline during programmatic verification")
            _persist_progress(
                "generating_batch",
                f"Verified {len(staged)}/{job.requested_count}. Remaining: {max(0, job.requested_count - len(staged))}.",
            )
            _recheck_pending()
            if added_prog == 0 and local_gen_round >= 3:
                _try_targeted_repair(last_rejection_diags or [{
                    "stage": "generator", "reason": "Repeated duplicate inputs across different seeds; broaden deterministic seed-dependent diversity."
                }])

        # Step 3: Adaptive LLM completion batches (5-10 tests per batch) until EXACT target reached
        consecutive_empty_batches = 0
        while len(staged) < job.requested_count and job.batch_rounds_used < job.max_batch_rounds:
            needed = job.requested_count - len(staged)
            # Adaptive batch size: 5-10 for bulk completion, small buffered batch when only 1-4 remain
            if needed >= TESTGEN_BATCH_SIZE_MIN:
                batch_size = min(TESTGEN_BATCH_SIZE_MAX, needed + 2)
            else:
                batch_size = max(needed + 2, min(TESTGEN_BATCH_SIZE_MIN, needed + 3))

            # Identify underrepresented categories
            cat_counts = {c: 0 for c in TEST_CATEGORIES}
            for t in staged:
                c = str(t.get("category") or "random").lower()
                if c in cat_counts:
                    cat_counts[c] += 1
            missing_cats = [c for c, cnt in sorted(cat_counts.items(), key=lambda kv: kv[1])[:3]]
            existing_notes = [
                f"{t.get('note') or t.get('category') or ''}: {t.get('input_data', '')[:150]}"
                for t in staged
            ]

            _persist_progress(
                "generating_batch",
                f"Verified {len(staged)}/{job.requested_count}. Generating {needed} additional valid test(s)...",
            )

            raw_batch = _call_ai(
                _build_completion_batch_prompt(
                    job.statement_md,
                    batch_size,
                    missing_cats,
                    existing_notes,
                    job.custom_prompt,
                )
            )
            job.batch_rounds_used += 1

            if not raw_batch:
                raise RuntimeError("AI provider unavailable while completing remaining tests")

            parsed_b = _parse_bundle_from_text(raw_batch)
            if parsed_b.get("truncated_recovered"):
                notes.append(f"Batch #{job.batch_rounds_used} response truncated; recovered valid items and continuing.")

            added, fatal_ref, judge_off = _ingest_candidates(parsed_b.get("inputs") or [], parsed_b)
            if fatal_ref and _try_solution_repair("; ".join(notes[-3:])):
                for it in parsed_b.get("inputs") or []:
                    seen_hashes.discard(_input_hash(str(it.get("input_data", ""))))
                added, fatal_ref, judge_off = _ingest_candidates(parsed_b.get("inputs") or [], {})
            if fatal_ref:
                job.error_message = "; ".join(notes[-3:]) or "Reference solution verification failed."
                pending.extend(staged)
                staged.clear()
                _persist_progress("failed", job.error_message, status_override="failed")
                job.finished_at = datetime.utcnow()
                db.commit()
                return serialize_testgen_job(job)
            if judge_off:
                raise JudgeOfflineError("Judge worker offline during batch verification")
            _recheck_pending()

            if added == 0:
                consecutive_empty_batches += 1
                notes.append(f"Batch #{job.batch_rounds_used} yielded 0 new verified tests (duplicates/invalid rejected).")
            else:
                consecutive_empty_batches = 0

            _persist_progress(
                "validating_batch",
                f"Verified {len(staged)}/{job.requested_count}. Remaining: {max(0, job.requested_count - len(staged))}.",
            )

            # Prevent spinning forever if provider keeps returning only duplicates/invalid tests
            if consecutive_empty_batches >= 4:
                break

        # Step 4: Enforce exact count invariant!
        missing_samples = [
            sample for sample in official_samples if not any(
                _input_hash(t["input_data"]) == _input_hash(sample["input_data"])
                and compare_outputs_exact(t["expected_output"], sample["sample_hint_output"])
                for t in staged
            )
        ]
        if missing_samples:
            job.error_message = f"{len(missing_samples)} explicit statement sample(s) were not verified; repair components before publishing."
            job.finished_at = datetime.utcnow()
            _persist_progress("failed", job.error_message, status_override="failed")
            return serialize_testgen_job(job)
        if len(staged) >= job.requested_count and job.brute_verified:
            staged = select_exact_coverage_tests(staged, job.requested_count, subtasks)
            pending.clear()
            # Final invariant verification: EXACT count AND every test VERIFIED
            assert len(staged) == job.requested_count
            assert all(t.get("integrity_status") == "VERIFIED" for t in staged)
            promote_verified_generator(db, job, staged)
            job.error_message = None
            job.finished_at = datetime.utcnow()
            _persist_progress(
                "completed",
                f"Completed: {len(staged)}/{job.requested_count} verified test cases ready.",
                status_override="completed",
            )
            return serialize_testgen_job(job)

        # Partial result: NEVER report SUCCESS — mark INCOMPLETE (if partial verified exist) or FAILED
        final_status = "incomplete" if len(staged) > 0 else "failed"
        job.error_message = (
            f"Reached generation limit with {len(staged)}/{job.requested_count} verified tests "
            f"({job.rejected_count} rejected, {job.duplicate_count} duplicates). Resume to generate the remaining "
            f"{job.requested_count - len(staged)} test(s)."
        )
        job.finished_at = datetime.utcnow()
        _persist_progress(final_status, job.error_message, status_override=final_status)
        return serialize_testgen_job(job)

    except (JudgeOfflineError, RuntimeError, urllib.error.URLError) as exc:
        err_msg = str(exc)
        job.error_message = err_msg
        if job.attempts < (job.max_attempts or TESTGEN_MAX_ATTEMPTS):
            backoff_sec = min(1800, 15 * (2 ** max(0, job.attempts - 1)))
            job.next_retry_at = datetime.utcnow() + timedelta(seconds=backoff_sec)
            _persist_progress(
                "retry_wait",
                f"Temporary error ({len(staged)}/{job.requested_count} verified preserved); retrying in {backoff_sec}s.",
                status_override="retry_wait",
            )
        else:
            final_st = "incomplete" if len(staged) > 0 else "failed"
            job.finished_at = datetime.utcnow()
            _persist_progress(final_st, err_msg, status_override=final_st)
        return serialize_testgen_job(job)


def publish_testgen_job(
    db: Session,
    job_id: int,
    *,
    problem_id: Optional[int] = None,
    approve_contest_changes: bool = False,
    rejudge_affected: bool = True,
    admin_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Atomically publish a COMPLETED verified test generation job to its target problem.

    - Refuses publishing any INCOMPLETE / FAILED / partial job (existing working tests stay untouched!).
    - Stages changes for active/finalized official contests until `approve_contest_changes=True`.
    - Saves rollback history before replacing tests.
    """
    job = db.get(TestGenerationJob, job_id)
    if not job:
        raise ValueError(f"TestGenerationJob #{job_id} not found")
    target_pid = problem_id or job.problem_id
    if not target_pid:
        raise ValueError("Job is not attached to a saved problem_id")
    if job.problem_id is not None and job.problem_id != target_pid:
        raise ValueError("Job belongs to a different problem")
    if job.problem_id is None:
        job.problem_id = target_pid

    staged: List[Dict[str, Any]] = _safe_json(job.staged_tests_json, [])
    if job.status not in ("completed", "staged_contest") or len(staged) != job.requested_count:
        raise ValueError(
            f"Cannot publish incomplete test generation job ({len(staged)}/{job.requested_count} verified; status={job.status}). "
            "Existing test cases were left untouched."
        )
    if not all(t.get("integrity_status") == "VERIFIED" for t in staged):
        raise ValueError("Cannot publish job containing unverified tests.")

    p = db.get(Problem, job.problem_id)
    if not p:
        raise ValueError(f"Problem #{job.problem_id} not found")
    if strip_student_pii(p.statement_md or "") != job.statement_md:
        raise ValueError("Problem statement changed after generation; regenerate before publishing")
    if not job.brute_verified or _verification_key(job) not in _safe_json(job.notes_json, []):
        raise ValueError("Job has no current independent verification evidence; regenerate before publishing")

    if has_official_active_or_finalized_contest(db, p.id) and not approve_contest_changes:
        job.status = "staged_contest"
        job.status_message = "Completed verified test set staged pending official contest admin approval."
        job.updated_at = datetime.utcnow()
        db.commit()
        raise PermissionError(
            "Problem belongs to an active or finalized official contest. Explicit approval (approve_contest_changes=true) is required."
        )

    now = datetime.utcnow()
    # Preserve rollback snapshot of previous test set
    prev_tcs = list(
        db.scalars(
            select(TestCase).where(TestCase.problem_id == p.id).order_by(TestCase.order_index.asc(), TestCase.id.asc())
        ).all()
    )
    prev_snapshot = [
        {
            "order_index": tc.order_index,
            "input_data": tc.input_data,
            "expected_output": tc.expected_output,
            "is_sample": tc.is_sample,
            "subtask": tc.subtask,
        }
        for tc in prev_tcs
    ]
    db.add(
        ProblemRevision(
            problem_id=p.id,
            editor_id=admin_id,
            title=p.title,
            statement_md=p.statement_md,
            subtask_config=p.subtask_config,
            note=f"Pre-publish snapshot before TestGenerationJob #{job.id} ({len(prev_tcs)} -> {len(staged)} verified tests)",
        )
    )
    db.add(
        TestRepairRevision(
            problem_id=p.id,
            test_case_id=prev_tcs[0].id if prev_tcs else None,
            action="bulk_testgen_publish",
            original_expected_output=json.dumps(prev_snapshot, ensure_ascii=False),
            new_expected_output=f"Published {len(staged)} verified tests from TestGenerationJob #{job.id}",
            applied_by=admin_id,
            applied_automatically=False,
            created_at=now,
        )
    )

    # Atomic replacement inside single transaction
    p.test_cases = [
        TestCase(
            input_data=t["input_data"],
            expected_output=t["expected_output"],
            is_sample=bool(t.get("is_sample", False)),
            order_index=idx,
            subtask=t.get("subtask"),
            integrity_status="VERIFIED",
            is_quarantined=False,
            content_hash=_input_hash(t["input_data"]),
            last_validated_at=now,
            validation_detail=t.get("validation_detail") or "Verified during TestGenerationJob",
        )
        for idx, t in enumerate(staged)
    ]
    if job.reference_solution_code:
        p.reference_solution_code = job.reference_solution_code
    if job.brute_solution_code:
        p.brute_solution_code = job.brute_solution_code
    if job.validator_code:
        p.validator_code = job.validator_code
    if job.constraints_json:
        p.constraints_json = job.constraints_json
    if job.explicit_override:
        p.target_test_count = job.requested_count
    p.integrity_status = "VERIFIED"
    p.last_validated_at = now
    db.flush()
    p.integrity_hash = compute_problem_integrity_hash(p, list(p.test_cases))
    job.published_at = now
    job.status = "completed"
    job.updated_at = now
    db.commit()

    rejudge_res = None
    if rejudge_affected and prev_tcs:
        try:
            rejudge_res = queue_targeted_rejudge_for_problem(
                db,
                p.id,
                reason=f"testgen_publish_job_{job.id}",
                rejudged_by=admin_id,
            )
        except Exception:
            rejudge_res = None

    return {
        "published": True,
        "problem_id": p.id,
        "job_id": job.id,
        "published_count": len(staged),
        "previous_count": len(prev_tcs),
        "rejudge": rejudge_res,
    }


def audit_incomplete_problems(db: Session) -> Dict[str, Any]:
    """Audit all problems for incomplete test sets (< target_test_count, default 40)."""
    problems = list(db.scalars(select(Problem).order_by(Problem.id.asc())).all())
    incomplete: List[Dict[str, Any]] = []
    exact_ok = 0
    custom_override_count = 0

    for p in problems:
        target = int(p.target_test_count) if getattr(p, "target_test_count", None) else DEFAULT_TEST_COUNT
        if getattr(p, "target_test_count", None):
            custom_override_count += 1
        tcs = list(db.scalars(select(TestCase).where(TestCase.problem_id == p.id)).all())
        valid_active = [
            tc for tc in tcs
            if not getattr(tc, "is_quarantined", False)
            and getattr(tc, "integrity_status", "") != "INVALID"
            and (tc.input_data or "").strip()
            and (tc.expected_output or "").strip()
        ]
        if len(valid_active) < target:
            incomplete.append({
                "problem_id": p.id,
                "code": p.code,
                "title": p.title,
                "target_test_count": target,
                "total_tests": len(tcs),
                "valid_active_tests": len(valid_active),
                "missing_count": target - len(valid_active),
                "in_official_contest": has_official_active_or_finalized_contest(db, p.id),
            })
        else:
            exact_ok += 1

    return {
        "default_test_count": DEFAULT_TEST_COUNT,
        "total_problems": len(problems),
        "meeting_target": exact_ok,
        "custom_target_problems": custom_override_count,
        "incomplete_count": len(incomplete),
        "incomplete_problems": incomplete,
    }


def queue_incomplete_problems_for_completion(
    db: Session,
    *,
    requested_by: Optional[int] = None,
    limit: int = 20,
) -> Dict[str, Any]:
    """Queue eligible incomplete problems for completion up to their target count (default 40),
    preserving existing verified tests. Official contests remain staged for admin approval.
    """
    audit = audit_incomplete_problems(db)
    queued_jobs: List[int] = []
    for item in audit["incomplete_problems"][:limit]:
        p = db.get(Problem, item["problem_id"])
        if not p or not (p.statement_md or "").strip():
            continue
        job = create_or_get_testgen_job(
            db,
            statement_md=p.statement_md,
            count=item["target_test_count"],
            problem_id=p.id,
            preserve_existing_tests=True,
            requested_by=requested_by,
        )
        queued_jobs.append(job.id)
    return {
        "queued_count": len(queued_jobs),
        "job_ids": queued_jobs,
        "incomplete_total": audit["incomplete_count"],
    }


# Synchronous Entrypoint (Backwards-Compatible + Enforces Exact Count!)
def generate_verified_tests_with_ai(
    statement_md: str,
    count: Optional[int] = None,
    custom_prompt: Optional[str] = None,
    api_key: Optional[str] = None,
    db: Optional[Session] = None,
    problem_id: Optional[int] = None,
    preserve_existing_tests: bool = False,
    requested_by: Optional[int] = None,
    ai_caller: Optional[Callable[[str], Optional[str]]] = None,
    max_batch_rounds: Optional[int] = None,
) -> Dict[str, Any]:
    """Run the full persistent adaptive test-generation pipeline synchronously.

    Enforces `DEFAULT_TEST_COUNT = 40` by default and NEVER reports `completed`/`VERIFIED`
    unless EXACTLY `requested_count` verified tests are produced.
    """
    owns_session = False
    if db is None:
        from .database import SessionLocal
        db = SessionLocal()
        owns_session = True
    try:
        job = create_or_get_testgen_job(
            db,
            statement_md=statement_md,
            count=count,
            custom_prompt=custom_prompt,
            problem_id=problem_id,
            preserve_existing_tests=preserve_existing_tests,
            requested_by=requested_by,
            max_batch_rounds=max_batch_rounds,
        )
        return process_testgen_job(db, job.id, api_key=api_key, ai_caller=ai_caller)
    finally:
        if owns_session:
            db.close()


def generate_tests_with_groq(
    statement_md: str,
    count: Optional[int] = None,
    custom_prompt: Optional[str] = None,
    api_key: Optional[str] = None,
    db: Optional[Session] = None,
) -> List[Dict]:
    """Backwards-compatible wrapper returning the verified test list."""
    res = generate_verified_tests_with_ai(
        statement_md=statement_md,
        count=count,
        custom_prompt=custom_prompt,
        api_key=api_key,
        db=db,
    )
    return res.get("tests") or []

