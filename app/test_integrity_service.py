"""Permanent Test Case Integrity & Automated Validation Engine for LVT Judge.

Provides:
- Version hashing for problems, constraints, reference/brute solutions, checkers, and tests.
- Deterministic structural checks (empty tests, duplicates, contradictory duplicates,
  sample consistency, subtask consistency, constraint checks).
- Sandboxed execution of reference solutions, independent brute-force implementations,
  input validators, and special checkers through the existing Docker / VPS Judge workers
  (never executing untrusted code directly on the backend host).
- Contestant-priority scheduling so live submissions always precede background audits.
- Transactional repair application, contest staging (active/finalized official contests
  require explicit admin approval), rollback via TestRepairRevision, and targeted
  idempotent submission rejudging with full SubmissionRejudgeLog history.
"""

from datetime import datetime, timedelta
import hashlib
import json
import math
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .judge_pool import (
    active_contestant_jobs,
    call_judge_http,
    get_active_judge_mode,
    has_active_judge_configured,
    probe_vps_judge,
)
from .models import (
    Contest,
    ContestProblem,
    Problem,
    Submission,
    SubmissionRejudgeLog,
    SystemSetting,
    TestCase,
    TestIntegrityFinding,
    TestRepairRevision,
    TestValidationJob,
    User,
)
from .subtask_service import evaluate_subtasks, get_problem_subtasks

AUTO_TEST_VALIDATION_KEY = "auto_test_validation"
LAST_AUDIT_AT_KEY = "test_integrity_last_audit_at"
AUTO_REPAIR_CONFIDENCE_THRESHOLD = 0.90
MAX_VALIDATION_TIME_LIMIT_MS = 5000
MAX_VALIDATION_MEMORY_MB = 256


class JudgeOfflineError(RuntimeError):
    """Raised when the active sandboxed judge is offline or temporarily unavailable."""


# ---------------------------------------------------------------------------
# Persistent Settings Helpers
# ---------------------------------------------------------------------------
def get_auto_test_validation_record(db: Session) -> Optional[SystemSetting]:
    try:
        return db.get(SystemSetting, AUTO_TEST_VALIDATION_KEY)
    except Exception:
        return None


def is_auto_test_validation_enabled(db: Session) -> bool:
    rec = get_auto_test_validation_record(db)
    if rec is None:
        return False
    return str(rec.value or "").strip().lower() in ("1", "true", "yes", "on")


def set_auto_test_validation_enabled(
    db: Session,
    enabled: bool,
    updated_by: Optional[int] = None,
) -> SystemSetting:
    rec = db.get(SystemSetting, AUTO_TEST_VALIDATION_KEY)
    val = "true" if enabled else "false"
    now = datetime.utcnow()
    if rec is None:
        rec = SystemSetting(
            key=AUTO_TEST_VALIDATION_KEY,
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


def record_last_successful_audit(db: Session, when: Optional[datetime] = None) -> None:
    ts = (when or datetime.utcnow()).isoformat()
    rec = db.get(SystemSetting, LAST_AUDIT_AT_KEY)
    now = when or datetime.utcnow()
    if rec is None:
        db.add(SystemSetting(key=LAST_AUDIT_AT_KEY, value=ts, updated_at=now))
    else:
        rec.value = ts
        rec.updated_at = now
    db.commit()


def get_last_successful_audit(db: Session) -> Optional[str]:
    rec = db.get(SystemSetting, LAST_AUDIT_AT_KEY)
    return rec.value if rec and rec.value else None


# ---------------------------------------------------------------------------
# Normalization & Version Hashing
# ---------------------------------------------------------------------------
def normalize_text(s: Optional[str]) -> str:
    lines = [line.rstrip() for line in (s or "").replace("\r\n", "\n").split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def compute_test_content_hash(tc: TestCase) -> str:
    payload = json.dumps(
        {
            "in": (tc.input_data or "").replace("\r\n", "\n"),
            "out": normalize_text(tc.expected_output),
            "sample": bool(tc.is_sample),
            "subtask": tc.subtask,
            "quarantined": bool(getattr(tc, "is_quarantined", False)),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_problem_integrity_hash(problem: Problem, test_cases: List[TestCase]) -> str:
    payload = json.dumps(
        {
            "statement_md": (problem.statement_md or "").strip(),
            "constraints_json": (getattr(problem, "constraints_json", None) or "").strip(),
            "reference_solution_code": (getattr(problem, "reference_solution_code", None) or "").strip(),
            "reference_solution_lang": getattr(problem, "reference_solution_lang", None) or "python3",
            "brute_solution_code": (getattr(problem, "brute_solution_code", None) or "").strip(),
            "brute_solution_lang": getattr(problem, "brute_solution_lang", None) or "python3",
            "validator_code": (getattr(problem, "validator_code", None) or "").strip(),
            "checker_type": getattr(problem, "checker_type", None) or "exact",
            "checker_code": (getattr(problem, "checker_code", None) or "").strip(),
            "checker_tolerance": getattr(problem, "checker_tolerance", None),
            "subtask_config": (problem.subtask_config or "").strip(),
            "io_filename": problem.io_filename or "",
            "sample_input": normalize_text(problem.sample_input),
            "sample_output": normalize_text(problem.sample_output),
            "tests": [
                {
                    "id": tc.id,
                    "order_index": tc.order_index,
                    "hash": compute_test_content_hash(tc),
                }
                for tc in sorted(test_cases, key=lambda x: (x.order_index, x.id or 0))
            ],
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Output Comparison & Checker Support (Exact / Float / Special Judge)
# ---------------------------------------------------------------------------
def compare_outputs_exact(expected: str, actual: str) -> bool:
    return normalize_text(expected) == normalize_text(actual)


def compare_outputs_float(expected: str, actual: str, tolerance: float = 1e-6) -> Tuple[bool, str]:
    exp_tokens = normalize_text(expected).split()
    act_tokens = normalize_text(actual).split()
    if len(exp_tokens) != len(act_tokens):
        return False, f"Token count mismatch: expected {len(exp_tokens)}, got {len(act_tokens)}"
    tol = max(1e-12, float(tolerance or 1e-6))
    for i, (et, at) in enumerate(zip(exp_tokens, act_tokens)):
        if et == at:
            continue
        try:
            ef = float(et)
            af = float(at)
            if math.isnan(af) or math.isinf(af):
                return False, f"Token #{i + 1} is NaN/Inf ({at})"
            diff = abs(ef - af)
            scale = max(1.0, abs(ef))
            if diff > tol * scale:
                return False, f"Token #{i + 1} differs: expected {et}, got {at} (tol={tol})"
        except ValueError:
            return False, f"Token #{i + 1} mismatch: expected {et!r}, got {at!r}"
    return True, "Float match within tolerance"


def _strip_code_fences(code: str) -> str:
    s = (code or "").strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    return s


# ---------------------------------------------------------------------------
# Sandboxed Execution Helpers (Reuses Docker / VPS Judge, Never Host Subprocess)
# ---------------------------------------------------------------------------
def wait_for_contestant_priority(
    *,
    max_wait_sec: float = 10.0,
    check_vps: bool = False,
) -> None:
    """Yield briefly if live contestant submissions are running."""
    deadline = time.monotonic() + max_wait_sec
    while time.monotonic() < deadline:
        if active_contestant_jobs() > 0:
            time.sleep(0.25)
            continue
        if check_vps:
            try:
                vps = probe_vps_judge(timeout=1.5)
                if vps.get("configured") and vps.get("available"):
                    if int(vps.get("active_jobs", 0)) > 0 or int(vps.get("queued_jobs", 0)) > 0:
                        time.sleep(0.4)
                        continue
            except Exception:
                pass
        break


def run_code_in_sandbox(
    *,
    language: str,
    source_code: str,
    stdin_data: str,
    time_limit_ms: int = 2000,
    memory_limit_mb: int = 256,
    db: Optional[Session] = None,
    respect_contestant_priority: bool = True,
) -> Dict[str, Any]:
    """Run untrusted code inside the active sandboxed judge (/run endpoint).

    Raises JudgeOfflineError if the active judge is not configured or unreachable.
    """
    if respect_contestant_priority:
        wait_for_contestant_priority(max_wait_sec=5.0, check_vps=False)

    mode = get_active_judge_mode(db)
    if not has_active_judge_configured(db):
        raise JudgeOfflineError("Active judge worker is not configured")

    eff_tl = max(200, min(int(time_limit_ms or 2000), MAX_VALIDATION_TIME_LIMIT_MS))
    eff_ml = max(64, min(int(memory_limit_mb or 256), MAX_VALIDATION_MEMORY_MB))
    payload = {
        "language": language or "python3",
        "source_code": _strip_code_fences(source_code),
        "stdin": stdin_data or "",
        "time_limit_ms": eff_tl,
        "memory_limit_mb": eff_ml,
    }
    try:
        return call_judge_http("/run", payload, method="POST", timeout=30, db=db, mode=mode)
    except HTTPException as exc:
        if exc.status_code in (501, 502, 503, 504):
            raise JudgeOfflineError(f"Judge unavailable ({exc.status_code}): {exc.detail}") from exc
        raise


def run_batch_in_sandbox(
    *,
    language: str,
    source_code: str,
    inputs: List[Dict[str, Any]],
    time_limit_ms: int = 2000,
    memory_limit_mb: int = 256,
    io_filename: Optional[str] = None,
    db: Optional[Session] = None,
    respect_contestant_priority: bool = True,
) -> Dict[str, Any]:
    """Run a program across multiple inputs in a single sandboxed /judge compile+run batch.

    This avoids recompiling C++ for every test case and drastically reduces load on 1-vCPU VPS.
    Each item in `inputs` is `{"id": int, "input_data": str, "expected_output": str}`.
    """
    if respect_contestant_priority:
        wait_for_contestant_priority(max_wait_sec=5.0, check_vps=False)

    mode = get_active_judge_mode(db)
    if not has_active_judge_configured(db):
        raise JudgeOfflineError("Active judge worker is not configured")

    eff_tl = max(200, min(int(time_limit_ms or 2000), MAX_VALIDATION_TIME_LIMIT_MS))
    eff_ml = max(64, min(int(memory_limit_mb or 256), MAX_VALIDATION_MEMORY_MB))
    payload = {
        "language": language or "python3",
        "source_code": _strip_code_fences(source_code),
        "time_limit_ms": eff_tl,
        "memory_limit_mb": eff_ml,
        "io_filename": io_filename,
        "test_cases": [
            {
                "id": item.get("id"),
                "input_data": item.get("input_data", "") or "",
                "expected_output": item.get("expected_output", "") or "",
            }
            for item in inputs
        ],
    }
    try:
        return call_judge_http("/judge", payload, method="POST", timeout=120, db=db, mode=mode)
    except HTTPException as exc:
        if exc.status_code in (501, 502, 503, 504):
            raise JudgeOfflineError(f"Judge unavailable ({exc.status_code}): {exc.detail}") from exc
        raise


def run_special_checker_in_sandbox(
    *,
    checker_code: str,
    input_data: str,
    expected_output: str,
    actual_output: str,
    db: Optional[Session] = None,
) -> Tuple[bool, str]:
    """Execute a problem's custom Python checker inside the sandboxed judge.

    Contract: checker_code defines `check(input_data, expected_output, actual_output)`
    returning `bool` or `(bool, str)`, OR reads JSON from stdin and prints `OK` / exits 0.
    """
    clean_checker = _strip_code_fences(checker_code)
    wrapper = (
        "import json, sys\n"
        "_raw = sys.stdin.read()\n"
        "_payload = json.loads(_raw)\n"
        "_inp = _payload.get('input', '')\n"
        "_exp = _payload.get('expected', '')\n"
        "_act = _payload.get('actual', '')\n"
        f"{clean_checker}\n"
        "if 'check' in globals() and callable(globals()['check']):\n"
        "    _res = check(_inp, _exp, _act)\n"
        "    if isinstance(_res, tuple):\n"
        "        _ok, _msg = bool(_res[0]), str(_res[1])\n"
        "    else:\n"
        "        _ok, _msg = bool(_res), ('OK' if _res else 'Checker rejected output')\n"
        "    print(json.dumps({'ok': _ok, 'message': _msg}))\n"
        "    sys.exit(0 if _ok else 1)\n"
    )
    res = run_code_in_sandbox(
        language="python3",
        source_code=wrapper,
        stdin_data=json.dumps({"input": input_data, "expected": expected_output, "actual": actual_output}),
        time_limit_ms=2000,
        memory_limit_mb=128,
        db=db,
    )
    if res.get("status") == "OK":
        stdout = (res.get("stdout") or "").strip()
        try:
            parsed = json.loads(stdout.splitlines()[-1]) if stdout else {}
            if isinstance(parsed, dict) and "ok" in parsed:
                return bool(parsed["ok"]), str(parsed.get("message") or "OK")
        except Exception:
            pass
        return True, stdout[:200] or "Special checker accepted"
    err_detail = (res.get("stdout") or res.get("stderr") or res.get("status") or "Checker rejected").strip()
    try:
        parsed = json.loads(err_detail.splitlines()[-1])
        if isinstance(parsed, dict) and "message" in parsed:
            return False, str(parsed["message"])
    except Exception:
        pass
    return False, err_detail[:250]


def validate_input_with_code(
    *,
    validator_code: str,
    input_data: str,
    db: Optional[Session] = None,
) -> Tuple[bool, str]:
    """Run a problem's Python input validator inside the sandboxed judge.

    Validator contract:
    - Either defines `validate(input_data: str)` raising AssertionError/ValueError or returning False/(False, msg),
    - Or reads stdin directly and exits non-zero on invalid input.
    """
    clean_val = _strip_code_fences(validator_code)
    wrapper = (
        "import json, sys\n"
        "_inp = sys.stdin.read()\n"
        "import io as _io\n"
        "sys.stdin = _io.StringIO(_inp)\n"
        f"{clean_val}\n"
        "if 'validate' in globals() and callable(globals()['validate']):\n"
        "    _res = validate(_inp)\n"
        "    if isinstance(_res, tuple):\n"
        "        _ok, _msg = bool(_res[0]), str(_res[1])\n"
        "    elif _res is None:\n"
        "        _ok, _msg = True, 'ok'\n"
        "    else:\n"
        "        _ok, _msg = bool(_res), ('ok' if _res else 'Validator returned False')\n"
        "    if not _ok:\n"
        "        sys.stderr.write(_msg)\n"
        "        sys.exit(1)\n"
    )
    res = run_code_in_sandbox(
        language="python3",
        source_code=wrapper,
        stdin_data=input_data,
        time_limit_ms=2000,
        memory_limit_mb=128,
        db=db,
    )
    if res.get("status") == "OK":
        return True, "Validator passed"
    msg = (res.get("stderr") or res.get("stdout") or res.get("status") or "Invalid input").strip()
    return False, msg[:300]


# ---------------------------------------------------------------------------
# Deterministic Constraint & Structural Checks
# ---------------------------------------------------------------------------
def check_constraints_json(constraints_json: Optional[str], input_data: str) -> Tuple[bool, str, str]:
    """Validate structured JSON constraints deterministically (no sandbox needed).

    Supported optional fields in constraints_json:
    - `array_first_token_is_count`: bool (line 1 is integer N, remaining tokens == N)
    - `first_int_min`, `first_int_max`: bounds on token[0]
    - `value_min`, `value_max`: bounds on all integer tokens (after header if array_first_token_is_count)
    - `min_tokens`, `max_tokens`: bounds on total whitespace tokens
    - `forbid_overflow_int64`: bool (all integer tokens within [-2^63, 2^63-1])
    Returns `(ok, issue_type, message)`.
    """
    if not constraints_json:
        return True, "ok", ""
    try:
        cfg = json.loads(constraints_json) if isinstance(constraints_json, str) else constraints_json
        if not isinstance(cfg, dict):
            return True, "ok", ""
    except Exception:
        return True, "ok", ""

    tokens = (input_data or "").split()
    if cfg.get("min_tokens") is not None and len(tokens) < int(cfg["min_tokens"]):
        return False, "invalid_input", f"Expected at least {cfg['min_tokens']} tokens, got {len(tokens)}"
    if cfg.get("max_tokens") is not None and len(tokens) > int(cfg["max_tokens"]):
        return False, "constraint_violation", f"Expected at most {cfg['max_tokens']} tokens, got {len(tokens)}"

    if cfg.get("array_first_token_is_count"):
        if not tokens:
            return False, "empty_test", "Empty input"
        try:
            n = int(tokens[0])
        except ValueError:
            return False, "invalid_input", f"First token {tokens[0]!r} is not an integer"
        actual_cnt = len(tokens) - 1
        if actual_cnt != n:
            return False, "element_count_mismatch", f"Declared N={n} elements, but found {actual_cnt}"
        if cfg.get("first_int_min") is not None and n < int(cfg["first_int_min"]):
            return False, "constraint_violation", f"N={n} < min {cfg['first_int_min']}"
        if cfg.get("first_int_max") is not None and n > int(cfg["first_int_max"]):
            return False, "constraint_violation", f"N={n} > max {cfg['first_int_max']}"
        val_tokens = tokens[1:]
    else:
        val_tokens = tokens
        if tokens and (cfg.get("first_int_min") is not None or cfg.get("first_int_max") is not None):
            try:
                v0 = int(tokens[0])
                if cfg.get("first_int_min") is not None and v0 < int(cfg["first_int_min"]):
                    return False, "constraint_violation", f"First integer {v0} < min {cfg['first_int_min']}"
                if cfg.get("first_int_max") is not None and v0 > int(cfg["first_int_max"]):
                    return False, "constraint_violation", f"First integer {v0} > max {cfg['first_int_max']}"
            except ValueError:
                return False, "invalid_input", f"First token {tokens[0]!r} is not an integer"

    if cfg.get("value_min") is not None or cfg.get("value_max") is not None or cfg.get("forbid_overflow_int64"):
        vmin = int(cfg["value_min"]) if cfg.get("value_min") is not None else None
        vmax = int(cfg["value_max"]) if cfg.get("value_max") is not None else None
        for idx, tok in enumerate(val_tokens):
            try:
                val = int(tok)
            except ValueError:
                if cfg.get("integers_only"):
                    return False, "invalid_input", f"Non-integer token {tok!r} at position {idx + 1}"
                continue
            if cfg.get("forbid_overflow_int64") and (val < -(2**63) or val > 2**63 - 1):
                return False, "integer_overflow", f"Value {val} exceeds signed 64-bit integer range"
            if vmin is not None and val < vmin:
                return False, "constraint_violation", f"Value {val} < min {vmin}"
            if vmax is not None and val > vmax:
                return False, "constraint_violation", f"Value {val} > max {vmax}"

    return True, "ok", ""


def compare_with_problem_checker(
    problem: Problem,
    input_data: str,
    expected_output: str,
    actual_output: str,
    db: Optional[Session] = None,
) -> Tuple[bool, str]:
    ctype = (getattr(problem, "checker_type", None) or "exact").strip().lower()
    if ctype == "float":
        tol = getattr(problem, "checker_tolerance", None) or 1e-6
        return compare_outputs_float(expected_output, actual_output, tolerance=tol)
    if ctype == "special" and getattr(problem, "checker_code", None):
        return run_special_checker_in_sandbox(
            checker_code=problem.checker_code,
            input_data=input_data,
            expected_output=expected_output,
            actual_output=actual_output,
            db=db,
        )
    ok = compare_outputs_exact(expected_output, actual_output)
    return ok, "Exact match" if ok else "Output mismatch"


# ---------------------------------------------------------------------------
# Contest & Submission Impact Queries
# ---------------------------------------------------------------------------
def get_affected_contests(db: Session, problem_id: int) -> List[Dict[str, Any]]:
    now = datetime.utcnow()
    rows = db.execute(
        select(Contest)
        .join(ContestProblem, ContestProblem.contest_id == Contest.id)
        .where(ContestProblem.problem_id == problem_id)
        .order_by(Contest.start_time.desc())
    ).scalars().all()
    out = []
    for c in rows:
        if now < c.start_time:
            status = "upcoming"
        elif now <= c.end_time:
            status = "active"
        else:
            status = "ended"
        out.append({
            "id": c.id,
            "code": c.code,
            "title": c.title,
            "status": status,
            "requires_approval": status in ("active", "ended"),
        })
    return out


def has_official_active_or_finalized_contest(db: Session, problem_id: int) -> bool:
    return any(c["requires_approval"] for c in get_affected_contests(db, problem_id))


def count_affected_submissions(db: Session, problem_id: int) -> int:
    return int(db.scalar(select(func.count(Submission.id)).where(Submission.problem_id == problem_id)) or 0)


# ---------------------------------------------------------------------------
# Core Problem Validation Pipeline
# ---------------------------------------------------------------------------
def _detect_integer_overflow_suspect(ref_out: str, brute_out: Optional[str]) -> bool:
    """Detect classic 32-bit signed overflow signature between two outputs."""
    if not brute_out or normalize_text(ref_out) == normalize_text(brute_out):
        return False
    r_toks = normalize_text(ref_out).split()
    b_toks = normalize_text(brute_out).split()
    if len(r_toks) != len(b_toks):
        return False
    for rt, bt in zip(r_toks, b_toks):
        if rt == bt:
            continue
        try:
            ri, bi = int(rt), int(bt)
            # Signed 32-bit wraparound signature: diff is a non-zero multiple of 2^32, or |bi| > 2^31-1
            if abs(bi) >= 2**31 and ((bi - ri) % (2**32) == 0):
                return True
        except ValueError:
            pass
    return False


def validate_problem_tests(
    db: Session,
    problem_id: int,
    *,
    job_id: Optional[int] = None,
    auto_repair: bool = False,
    admin_id: Optional[int] = None,
    respect_contestant_priority: bool = True,
) -> Dict[str, Any]:
    """Execute full integrity validation for all tests of a problem.

    1. Structural checks (empty, duplicates, contradictory duplicates, subtask validity, JSON constraints).
    2. Input validator execution in sandbox (if configured) -> quarantines invalid inputs.
    3. Reference solution execution in sandbox (if configured) -> computes authoritative outputs.
    4. Independent brute-force cross-check in sandbox (if configured) -> verifies reference correctness
       and catches integer overflow / edge-case bugs.
    5. Checker-aware comparison (exact / float / special).
    6. Classifies every test and problem as VERIFIED, INVALID, or UNVERIFIED.
    7. If `auto_repair=True` and problem is NOT in an active/finalized official contest, applies
       high-confidence (`confidence >= 0.90`) verified expected-output repairs transactionally.
       For active/finalized official contests, stages repairs as `staged_contest`.
    """
    t0 = time.perf_counter()
    p = db.get(Problem, problem_id)
    if not p:
        raise ValueError(f"Problem #{problem_id} not found")

    tcs = list(
        db.scalars(
            select(TestCase)
            .where(TestCase.problem_id == p.id)
            .order_by(TestCase.order_index.asc(), TestCase.id.asc())
        ).all()
    )
    now = datetime.utcnow()
    affected_contests = get_affected_contests(db, p.id)
    in_official_contest = any(c["requires_approval"] for c in affected_contests)
    affected_subs = count_affected_submissions(db, p.id)

    # Clear active findings from prior runs that were not applied/rolled_back so table reflects latest audit cleanly
    old_findings = db.scalars(
        select(TestIntegrityFinding).where(
            TestIntegrityFinding.problem_id == p.id,
            TestIntegrityFinding.repair_state.in_(["none", "proposed", "staged_contest"]),
        )
    ).all()
    for f in old_findings:
        db.delete(f)
    db.flush()

    if not tcs:
        p.integrity_status = "INVALID"
        p.last_validated_at = now
        p.integrity_hash = compute_problem_integrity_hash(p, tcs)
        db.add(
            TestIntegrityFinding(
                job_id=job_id,
                problem_id=p.id,
                test_case_id=None,
                test_order_index=0,
                status="INVALID",
                issue_type="empty_test",
                original_input_preview="",
                original_expected_output="",
                proposed_expected_output=None,
                confidence=1.0,
                evidence_json=json.dumps(
                    {
                        "detail": "Problem has zero test cases.",
                        "affected_submissions": affected_subs,
                        "affected_contests": affected_contests,
                    },
                    ensure_ascii=False,
                ),
                repair_state="none",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
        return {
            "problem_id": p.id,
            "problem_code": p.code,
            "status": "INVALID",
            "total_tests": 0,
            "verified_tests": 0,
            "invalid_tests": 0,
            "unverified_tests": 0,
            "discrepancies": 1,
            "auto_repaired": 0,
            "staged_contest": 0,
            "brute_verified": False,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        }

    # --- Phase 1: Deterministic structural & duplicate analysis ---
    seen_inputs: Dict[str, Tuple[int, str]] = {}
    duplicate_info: Dict[int, Tuple[int, bool]] = {}  # tc.id -> (first_idx, contradictory)
    valid_subtask_ids = {int(s.get("id", i + 1)) for i, s in enumerate(get_problem_subtasks(p))}

    for idx, tc in enumerate(tcs, 1):
        norm_in = normalize_text(tc.input_data)
        norm_out = normalize_text(tc.expected_output)
        if norm_in:
            if norm_in in seen_inputs:
                first_idx, first_out = seen_inputs[norm_in]
                duplicate_info[tc.id] = (first_idx, norm_out != first_out)
            else:
                seen_inputs[norm_in] = (idx, norm_out)

    # --- Phase 2: Input validation (JSON constraints + sandboxed validator_code) ---
    input_validity: Dict[int, Tuple[bool, str, str]] = {}
    val_code = (getattr(p, "validator_code", None) or "").strip()
    for tc in tcs:
        raw_in = tc.input_data or ""
        if not raw_in.strip():
            input_validity[tc.id] = (False, "empty_test", "Empty input data")
            continue
        ok_c, issue_c, msg_c = check_constraints_json(getattr(p, "constraints_json", None), raw_in)
        if not ok_c:
            input_validity[tc.id] = (False, issue_c, msg_c)
            continue
        if val_code:
            ok_v, msg_v = validate_input_with_code(validator_code=val_code, input_data=raw_in, db=db)
            if not ok_v:
                issue_v = "integer_overflow" if "overflow" in msg_v.lower() else (
                    "element_count_mismatch" if "count" in msg_v.lower() or "expected" in msg_v.lower() else "constraint_violation"
                )
                input_validity[tc.id] = (False, issue_v, msg_v)
                continue
        input_validity[tc.id] = (True, "ok", "")

    # --- Phase 3: Reference execution & Independent Brute-Force Differential Verification ---
    ref_code = (getattr(p, "reference_solution_code", None) or "").strip()
    ref_lang = getattr(p, "reference_solution_lang", None) or "python3"
    brute_code = (getattr(p, "brute_solution_code", None) or "").strip()
    brute_lang = getattr(p, "brute_solution_lang", None) or "python3"

    ref_outputs: Dict[int, Dict[str, Any]] = {}
    brute_outputs: Dict[int, Dict[str, Any]] = {}
    ref_compile_err: Optional[str] = None
    brute_compile_err: Optional[str] = None
    brute_verified = False
    reference_disagreements: Dict[int, Dict[str, Any]] = {}
    overflow_detected_ids: set[int] = set()

    valid_tcs = [tc for tc in tcs if input_validity[tc.id][0]]

    if ref_code and valid_tcs:
        batch_items = [
            {"id": tc.id, "input_data": tc.input_data or "", "expected_output": tc.expected_output or ""}
            for tc in valid_tcs
        ]
        ref_res = run_batch_in_sandbox(
            language=ref_lang,
            source_code=ref_code,
            inputs=batch_items,
            time_limit_ms=p.time_limit_ms or 2000,
            memory_limit_mb=p.memory_limit_mb or 256,
            io_filename=p.io_filename,
            db=db,
            respect_contestant_priority=respect_contestant_priority,
        )
        if ref_res.get("verdict") == "CE":
            ref_compile_err = (ref_res.get("compile_output") or "Reference solution failed to compile")[:400]
        else:
            for tc, r in zip(valid_tcs, ref_res.get("test_results") or []):
                ref_outputs[tc.id] = r

    if brute_code and valid_tcs:
        # Run brute-force on small tests (input <= 4096 bytes) so it finishes cleanly within bounded limits
        small_tcs = [tc for tc in valid_tcs if len((tc.input_data or "").encode("utf-8")) <= 4096]
        if small_tcs:
            brute_items = [
                {"id": tc.id, "input_data": tc.input_data or "", "expected_output": tc.expected_output or ""}
                for tc in small_tcs
            ]
            brute_res = run_batch_in_sandbox(
                language=brute_lang,
                source_code=brute_code,
                inputs=brute_items,
                time_limit_ms=min(max(p.time_limit_ms or 2000, 1500), 4000),
                memory_limit_mb=min(p.memory_limit_mb or 256, 256),
                io_filename=p.io_filename,
                db=db,
                respect_contestant_priority=respect_contestant_priority,
            )
            if brute_res.get("verdict") == "CE":
                brute_compile_err = (brute_res.get("compile_output") or "Brute-force solution failed to compile")[:400]
            else:
                for tc, r in zip(small_tcs, brute_res.get("test_results") or []):
                    brute_outputs[tc.id] = r

        # Cross-check reference vs brute-force on every test where both succeeded without TLE/RTE/MLE
        if ref_outputs and brute_outputs and not ref_compile_err and not brute_compile_err:
            compared = 0
            agreed = 0
            for tc in small_tcs:
                rr = ref_outputs.get(tc.id)
                br = brute_outputs.get(tc.id)
                if not rr or not br:
                    continue
                if rr.get("verdict") in ("TLE", "MLE", "RTE", "CE") or br.get("verdict") in ("TLE", "MLE", "RTE", "CE"):
                    continue
                compared += 1
                r_out = rr.get("output", "")
                b_out = br.get("output", "")
                same, cmp_msg = compare_with_problem_checker(p, tc.input_data or "", b_out, r_out, db=db)
                if same:
                    agreed += 1
                else:
                    if _detect_integer_overflow_suspect(r_out, b_out):
                        overflow_detected_ids.add(tc.id)
                    reference_disagreements[tc.id] = {
                        "ref_output": normalize_text(r_out),
                        "brute_output": normalize_text(b_out),
                        "detail": cmp_msg,
                    }
            if compared > 0 and agreed == compared:
                brute_verified = True

    # Check sample agreement for reference solution when brute-force wasn't provided
    sample_tcs = [tc for tc in valid_tcs if tc.is_sample]
    samples_verified = False
    if ref_outputs and sample_tcs and not reference_disagreements:
        all_samples_ok = True
        for stc in sample_tcs:
            rr = ref_outputs.get(stc.id)
            if not rr or rr.get("verdict") in ("TLE", "MLE", "RTE", "CE"):
                all_samples_ok = False
                break
            ok_s, _ = compare_with_problem_checker(
                p, stc.input_data or "", stc.expected_output or "", rr.get("output", ""), db=db
            )
            if not ok_s:
                all_samples_ok = False
                break
        samples_verified = all_samples_ok

    # --- Phase 4: Classify every test case and record findings ---
    verified_count = 0
    invalid_count = 0
    unverified_count = 0
    discrepancy_count = 0
    auto_repaired_ids: List[int] = []
    staged_count = 0

    for idx, tc in enumerate(tcs, 1):
        ok_in, issue_in, msg_in = input_validity[tc.id]
        raw_in = tc.input_data or ""
        stored_out = normalize_text(tc.expected_output)
        preview = raw_in[:200]
        dup = duplicate_info.get(tc.id)

        # Case A: Invalid input -> INVALID + Quarantine (never blindly rewrite inputs)
        if not ok_in:
            invalid_count += 1
            discrepancy_count += 1
            tc.integrity_status = "INVALID"
            tc.validation_detail = msg_in
            tc.last_validated_at = now
            quarantine_now = bool(auto_repair and not in_official_contest)
            if quarantine_now and not tc.is_quarantined:
                db.add(
                    TestRepairRevision(
                        problem_id=p.id,
                        test_case_id=tc.id,
                        action="quarantine_input",
                        original_input_data=tc.input_data or "",
                        original_expected_output=tc.expected_output or "",
                        new_expected_output=tc.expected_output or "",
                        original_is_quarantined=bool(tc.is_quarantined),
                        applied_by=admin_id,
                        applied_automatically=True,
                        evidence_json=json.dumps({"issue_type": issue_in, "detail": msg_in}, ensure_ascii=False),
                    )
                )
                tc.is_quarantined = True
            tc.content_hash = compute_test_content_hash(tc)
            rstate = "quarantined" if tc.is_quarantined else ("staged_contest" if in_official_contest else "proposed")
            if rstate == "staged_contest":
                staged_count += 1
            db.add(
                TestIntegrityFinding(
                    job_id=job_id,
                    problem_id=p.id,
                    test_case_id=tc.id,
                    test_order_index=idx,
                    status="INVALID",
                    issue_type=issue_in,
                    original_input_preview=preview,
                    original_expected_output=stored_out,
                    proposed_expected_output=None,
                    confidence=1.0,
                    evidence_json=json.dumps(
                        {
                            "detail": msg_in,
                            "quarantined": bool(tc.is_quarantined),
                            "affected_submissions": affected_subs,
                            "affected_contests": affected_contests,
                        },
                        ensure_ascii=False,
                    ),
                    repair_state=rstate,
                    created_at=now,
                    updated_at=now,
                )
            )
            continue

        # Case B: Reference vs Brute disagreement (or integer overflow in reference)
        if tc.id in reference_disagreements:
            dis = reference_disagreements[tc.id]
            is_ovf = tc.id in overflow_detected_ids
            issue_t = "integer_overflow" if is_ovf else "reference_disagreement"
            invalid_count += 1
            discrepancy_count += 1
            tc.integrity_status = "INVALID" if is_ovf else "UNVERIFIED"
            tc.validation_detail = (
                f"Integer overflow suspected in reference solution (ref={dis['ref_output']!r}, brute={dis['brute_output']!r})"
                if is_ovf
                else f"Reference and brute-force disagree (ref={dis['ref_output']!r}, brute={dis['brute_output']!r})"
            )
            tc.last_validated_at = now
            tc.content_hash = compute_test_content_hash(tc)
            db.add(
                TestIntegrityFinding(
                    job_id=job_id,
                    problem_id=p.id,
                    test_case_id=tc.id,
                    test_order_index=idx,
                    status=tc.integrity_status,
                    issue_type=issue_t,
                    original_input_preview=preview,
                    original_expected_output=stored_out,
                    proposed_expected_output=None,  # NEVER auto-repair on disagreement
                    confidence=0.0,
                    evidence_json=json.dumps(
                        {
                            "reference_output": dis["ref_output"],
                            "brute_output": dis["brute_output"],
                            "detail": tc.validation_detail,
                            "affected_submissions": affected_subs,
                            "affected_contests": affected_contests,
                        },
                        ensure_ascii=False,
                    ),
                    repair_state="none",
                    created_at=now,
                    updated_at=now,
                )
            )
            continue

        # Case C: Reference compile error or no reference solution
        if not ref_code or ref_compile_err:
            # Still flag deterministic structural defects (empty output, contradictory duplicate, bad subtask)
            if not stored_out:
                invalid_count += 1
                discrepancy_count += 1
                tc.integrity_status = "INVALID"
                tc.validation_detail = "Empty expected output"
                issue_t = "empty_test"
            elif dup and dup[1]:
                invalid_count += 1
                discrepancy_count += 1
                tc.integrity_status = "INVALID"
                tc.validation_detail = f"Contradictory duplicate of test #{dup[0]} (same input, different expected output)"
                issue_t = "contradictory_duplicate"
            elif valid_subtask_ids and tc.subtask is not None and tc.subtask not in valid_subtask_ids:
                invalid_count += 1
                discrepancy_count += 1
                tc.integrity_status = "INVALID"
                tc.validation_detail = f"Subtask {tc.subtask} not defined in subtask_config"
                issue_t = "subtask_mismatch"
            else:
                unverified_count += 1
                tc.integrity_status = "UNVERIFIED"
                tc.validation_detail = ref_compile_err or "No verified reference solution configured"
                issue_t = "execution_error" if ref_compile_err else "unverified_no_reference"

            tc.last_validated_at = now
            tc.content_hash = compute_test_content_hash(tc)
            if tc.integrity_status == "INVALID" or ref_compile_err or (dup is not None):
                if dup and not dup[1] and tc.integrity_status != "INVALID":
                    issue_t = "duplicate_test"
                    tc.validation_detail = f"Duplicate input of test #{dup[0]}"
                    discrepancy_count += 1
                db.add(
                    TestIntegrityFinding(
                        job_id=job_id,
                        problem_id=p.id,
                        test_case_id=tc.id,
                        test_order_index=idx,
                        status=tc.integrity_status,
                        issue_type=issue_t,
                        original_input_preview=preview,
                        original_expected_output=stored_out,
                        proposed_expected_output=None,
                        confidence=0.0,
                        evidence_json=json.dumps(
                            {
                                "detail": tc.validation_detail,
                                "affected_submissions": affected_subs,
                                "affected_contests": affected_contests,
                            },
                            ensure_ascii=False,
                        ),
                        repair_state="none",
                        created_at=now,
                        updated_at=now,
                    )
                )
            continue

        # Case D: Reference executed on this test
        rr = ref_outputs.get(tc.id)
        if not rr or rr.get("verdict") in ("TLE", "MLE", "RTE", "CE"):
            unverified_count += 1
            discrepancy_count += 1
            reason = f"Reference execution failed with {rr.get('verdict') if rr else 'NO_RESULT'}"
            tc.integrity_status = "UNVERIFIED"
            tc.validation_detail = reason
            tc.last_validated_at = now
            tc.content_hash = compute_test_content_hash(tc)
            db.add(
                TestIntegrityFinding(
                    job_id=job_id,
                    problem_id=p.id,
                    test_case_id=tc.id,
                    test_order_index=idx,
                    status="UNVERIFIED",
                    issue_type="execution_error",
                    original_input_preview=preview,
                    original_expected_output=stored_out,
                    proposed_expected_output=None,
                    confidence=0.0,
                    evidence_json=json.dumps(
                        {
                            "detail": reason,
                            "stderr": (rr.get("stderr") or "")[:300] if rr else "",
                            "affected_submissions": affected_subs,
                            "affected_contests": affected_contests,
                        },
                        ensure_ascii=False,
                    ),
                    repair_state="none",
                    created_at=now,
                    updated_at=now,
                )
            )
            continue

        ref_out = normalize_text(rr.get("output", ""))
        br = brute_outputs.get(tc.id)
        brute_out = normalize_text(br.get("output", "")) if br and br.get("verdict") not in ("TLE", "MLE", "RTE", "CE") else None

        # Determine confidence level:
        # - 0.98 if reference + independent brute-force agreed on differential testing (and no disagreements exist)
        # - 0.92 if brute-force wasn't provided, no disagreements exist, and reference passed all sample tests (and this isn't contradicting a sample)
        # - 0.60 otherwise (inconclusive -> requires admin review, never auto-repaired)
        if brute_verified and not reference_disagreements:
            confidence = 0.98
        elif not brute_code and samples_verified and not reference_disagreements and not tc.is_sample:
            confidence = 0.92
        else:
            confidence = 0.60

        # Check empty expected output or output mismatch using problem's checker
        if not stored_out:
            ok_match, cmp_msg = False, "Stored expected output is empty"
        else:
            ok_match, cmp_msg = compare_with_problem_checker(p, raw_in, stored_out, ref_out, db=db)

        if ok_match:
            # Output matches verified reference! Still check subtask validity and duplicates
            if valid_subtask_ids and tc.subtask is not None and tc.subtask not in valid_subtask_ids:
                invalid_count += 1
                discrepancy_count += 1
                tc.integrity_status = "INVALID"
                tc.validation_detail = f"Subtask {tc.subtask} not defined in subtask_config"
                tc.last_validated_at = now
                tc.content_hash = compute_test_content_hash(tc)
                db.add(
                    TestIntegrityFinding(
                        job_id=job_id,
                        problem_id=p.id,
                        test_case_id=tc.id,
                        test_order_index=idx,
                        status="INVALID",
                        issue_type="subtask_mismatch",
                        original_input_preview=preview,
                        original_expected_output=stored_out,
                        proposed_expected_output=None,
                        confidence=confidence,
                        evidence_json=json.dumps({"detail": tc.validation_detail}, ensure_ascii=False),
                        repair_state="none",
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                if confidence >= AUTO_REPAIR_CONFIDENCE_THRESHOLD or samples_verified or brute_verified:
                    verified_count += 1
                    tc.integrity_status = "VERIFIED"
                    tc.validation_detail = (
                        f"Verified by reference + brute-force ({cmp_msg})"
                        if brute_verified
                        else f"Verified by reference execution ({cmp_msg})"
                    )
                else:
                    unverified_count += 1
                    tc.integrity_status = "UNVERIFIED"
                    tc.validation_detail = "Reference matched stored output, but reference lacks brute-force/sample verification"
                tc.last_validated_at = now
                tc.content_hash = compute_test_content_hash(tc)
                if dup and not dup[1]:
                    discrepancy_count += 1
                    db.add(
                        TestIntegrityFinding(
                            job_id=job_id,
                            problem_id=p.id,
                            test_case_id=tc.id,
                            test_order_index=idx,
                            status=tc.integrity_status,
                            issue_type="duplicate_test",
                            original_input_preview=preview,
                            original_expected_output=stored_out,
                            proposed_expected_output=None,
                            confidence=1.0,
                            evidence_json=json.dumps(
                                {
                                    "detail": f"Duplicate input of test #{dup[0]}",
                                    "affected_submissions": affected_subs,
                                    "affected_contests": affected_contests,
                                },
                                ensure_ascii=False,
                            ),
                            repair_state="none",
                            created_at=now,
                            updated_at=now,
                        )
                    )
        else:
            # Discrepancy detected between stored expected_output and reference output!
            invalid_count += 1
            discrepancy_count += 1
            issue_t = "sample_mismatch" if tc.is_sample else ("empty_test" if not stored_out else "wrong_output")
            evidence = {
                "detail": cmp_msg,
                "reference_output": ref_out,
                "brute_output": brute_out,
                "brute_verified": brute_verified,
                "samples_verified": samples_verified,
                "checker_type": getattr(p, "checker_type", "exact") or "exact",
                "affected_submissions": affected_subs,
                "affected_contests": affected_contests,
            }
            can_auto_repair = (
                auto_repair
                and not in_official_contest
                and confidence >= AUTO_REPAIR_CONFIDENCE_THRESHOLD
                and not tc.is_sample
                and bool(ref_out)
                and (getattr(p, "checker_type", "exact") or "exact") == "exact"
            )
            if in_official_contest:
                rstate = "staged_contest"
                staged_count += 1
            elif can_auto_repair:
                rstate = "applied"
            else:
                rstate = "proposed"

            finding = TestIntegrityFinding(
                job_id=job_id,
                problem_id=p.id,
                test_case_id=tc.id,
                test_order_index=idx,
                status="VERIFIED" if can_auto_repair else "INVALID",
                issue_type=issue_t,
                original_input_preview=preview,
                original_expected_output=stored_out,
                proposed_expected_output=ref_out,
                confidence=confidence,
                evidence_json=json.dumps(evidence, ensure_ascii=False),
                repair_state=rstate,
                created_at=now,
                updated_at=now,
            )
            db.add(finding)
            db.flush()

            if can_auto_repair:
                rev = TestRepairRevision(
                    problem_id=p.id,
                    test_case_id=tc.id,
                    finding_id=finding.id,
                    action="repair_output",
                    original_input_data=tc.input_data or "",
                    original_expected_output=tc.expected_output or "",
                    new_expected_output=ref_out,
                    original_is_quarantined=bool(tc.is_quarantined),
                    applied_by=admin_id,
                    applied_automatically=True,
                    evidence_json=json.dumps(evidence, ensure_ascii=False),
                )
                db.add(rev)
                tc.expected_output = ref_out
                tc.integrity_status = "VERIFIED"
                tc.validation_detail = f"Auto-repaired (confidence={confidence:.2f})"
                tc.last_validated_at = now
                tc.content_hash = compute_test_content_hash(tc)
                verified_count += 1
                invalid_count -= 1
                auto_repaired_ids.append(tc.id)
            else:
                tc.integrity_status = "INVALID"
                tc.validation_detail = f"Stored output differs from verified reference ({cmp_msg})"
                tc.last_validated_at = now
                tc.content_hash = compute_test_content_hash(tc)

    # Overall problem classification
    if invalid_count > 0:
        p.integrity_status = "INVALID"
    elif verified_count == len(tcs) and unverified_count == 0:
        p.integrity_status = "VERIFIED"
    else:
        p.integrity_status = "UNVERIFIED"

    p.last_validated_at = now
    p.integrity_hash = compute_problem_integrity_hash(p, tcs)
    db.commit()

    # If auto-repairs were applied and submissions exist, queue targeted rejudging
    if auto_repaired_ids and affected_subs > 0:
        queue_targeted_rejudge_for_problem(
            db,
            p.id,
            reason="auto_test_repair",
            rejudged_by=admin_id,
        )

    record_last_successful_audit(db, now)
    return {
        "problem_id": p.id,
        "problem_code": p.code,
        "status": p.integrity_status,
        "total_tests": len(tcs),
        "verified_tests": verified_count,
        "invalid_tests": invalid_count,
        "unverified_tests": unverified_count,
        "discrepancies": discrepancy_count,
        "auto_repaired": len(auto_repaired_ids),
        "staged_contest": staged_count,
        "brute_verified": brute_verified,
        "samples_verified": samples_verified,
        "in_official_contest": in_official_contest,
        "affected_submissions": affected_subs,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
    }


# ---------------------------------------------------------------------------
# Transactional Repair Application, Rollback & Targeted Idempotent Rejudging
# ---------------------------------------------------------------------------
def apply_verified_repairs(
    db: Session,
    problem_id: int,
    *,
    finding_ids: Optional[List[int]] = None,
    approve_contest_changes: bool = False,
    admin_id: Optional[int] = None,
    rejudge_affected: bool = True,
) -> Dict[str, Any]:
    """Apply proposed/staged verified repairs transactionally with full revision snapshots."""
    p = db.get(Problem, problem_id)
    if not p:
        raise ValueError(f"Problem #{problem_id} not found")

    in_official_contest = has_official_active_or_finalized_contest(db, p.id)
    if in_official_contest and not approve_contest_changes:
        raise PermissionError(
            "Problem belongs to an active or finalized official contest. Explicit admin approval (approve_contest_changes=true) is required."
        )

    stmt = select(TestIntegrityFinding).where(
        TestIntegrityFinding.problem_id == p.id,
        TestIntegrityFinding.repair_state.in_(["proposed", "staged_contest"]),
    )
    if finding_ids is not None:
        stmt = stmt.where(TestIntegrityFinding.id.in_(finding_ids))
    findings = list(db.scalars(stmt.order_by(TestIntegrityFinding.id.asc())).all())

    now = datetime.utcnow()
    applied_revisions: List[int] = []
    quarantined_count = 0
    repaired_count = 0

    for f in findings:
        if not f.test_case_id:
            continue
        tc = db.get(TestCase, f.test_case_id)
        if not tc or tc.problem_id != p.id:
            continue

        if f.issue_type in ("invalid_input", "constraint_violation", "element_count_mismatch", "integer_overflow"):
            if tc.is_quarantined:
                f.repair_state = "quarantined"
                f.updated_at = now
                continue
            rev = TestRepairRevision(
                problem_id=p.id,
                test_case_id=tc.id,
                finding_id=f.id,
                action="quarantine_input",
                original_input_data=tc.input_data or "",
                original_expected_output=tc.expected_output or "",
                new_expected_output=tc.expected_output or "",
                original_is_quarantined=bool(tc.is_quarantined),
                applied_by=admin_id,
                applied_automatically=False,
                evidence_json=f.evidence_json,
                created_at=now,
            )
            db.add(rev)
            db.flush()
            tc.is_quarantined = True
            tc.integrity_status = "INVALID"
            tc.content_hash = compute_test_content_hash(tc)
            f.repair_state = "quarantined"
            f.updated_at = now
            applied_revisions.append(rev.id)
            quarantined_count += 1
        elif f.proposed_expected_output is not None and f.issue_type in ("wrong_output", "empty_test", "sample_mismatch"):
            if normalize_text(tc.expected_output) == normalize_text(f.proposed_expected_output):
                f.repair_state = "applied"
                f.updated_at = now
                continue
            rev = TestRepairRevision(
                problem_id=p.id,
                test_case_id=tc.id,
                finding_id=f.id,
                action="repair_output",
                original_input_data=tc.input_data or "",
                original_expected_output=tc.expected_output or "",
                new_expected_output=f.proposed_expected_output,
                original_is_quarantined=bool(tc.is_quarantined),
                applied_by=admin_id,
                applied_automatically=False,
                evidence_json=f.evidence_json,
                created_at=now,
            )
            db.add(rev)
            db.flush()
            tc.expected_output = f.proposed_expected_output
            tc.integrity_status = "VERIFIED"
            tc.last_validated_at = now
            tc.validation_detail = f"Repaired via revision #{rev.id}"
            tc.content_hash = compute_test_content_hash(tc)
            # Keep sample_output synchronized if sample test #1 was repaired
            if tc.is_sample and tc.order_index == 0 and p.sample_output:
                p.sample_output = f.proposed_expected_output
            f.status = "VERIFIED"
            f.repair_state = "applied"
            f.updated_at = now
            applied_revisions.append(rev.id)
            repaired_count += 1

    # Recompute problem status & hash
    all_tcs = list(db.scalars(select(TestCase).where(TestCase.problem_id == p.id)).all())
    if any(t.integrity_status == "INVALID" and not t.is_quarantined for t in all_tcs):
        p.integrity_status = "INVALID"
    elif all_tcs and all(t.integrity_status == "VERIFIED" or t.is_quarantined for t in all_tcs):
        p.integrity_status = "VERIFIED"
    else:
        p.integrity_status = "UNVERIFIED"
    p.integrity_hash = compute_problem_integrity_hash(p, all_tcs)
    db.commit()

    rejudge_info = {"queued": 0}
    if rejudge_affected and (repaired_count > 0 or quarantined_count > 0):
        rejudge_info = queue_targeted_rejudge_for_problem(
            db,
            p.id,
            repair_revision_id=applied_revisions[-1] if applied_revisions else None,
            reason="test_repair",
            rejudged_by=admin_id,
        )

    return {
        "problem_id": p.id,
        "repaired_count": repaired_count,
        "quarantined_count": quarantined_count,
        "revision_ids": applied_revisions,
        "integrity_status": p.integrity_status,
        "rejudge": rejudge_info,
    }


def rollback_repair_revision(
    db: Session,
    problem_id: int,
    *,
    revision_id: Optional[int] = None,
    admin_id: Optional[int] = None,
    rejudge_affected: bool = True,
) -> Dict[str, Any]:
    """Roll back a specific TestRepairRevision (or the latest un-rolled-back revision for the problem)."""
    p = db.get(Problem, problem_id)
    if not p:
        raise ValueError(f"Problem #{problem_id} not found")

    if revision_id is not None:
        rev = db.get(TestRepairRevision, revision_id)
        if not rev or rev.problem_id != p.id:
            raise ValueError(f"Repair revision #{revision_id} not found for problem #{p.id}")
    else:
        rev = db.scalar(
            select(TestRepairRevision)
            .where(
                TestRepairRevision.problem_id == p.id,
                TestRepairRevision.rolled_back_at.is_(None),
            )
            .order_by(TestRepairRevision.id.desc())
        )
        if not rev:
            raise ValueError("No active repair revision available to roll back")

    if rev.rolled_back_at is not None:
        return {"problem_id": p.id, "revision_id": rev.id, "already_rolled_back": True, "rejudge": {"queued": 0}}

    now = datetime.utcnow()
    if rev.test_case_id:
        tc = db.get(TestCase, rev.test_case_id)
        if tc and tc.problem_id == p.id:
            tc.expected_output = rev.original_expected_output
            tc.is_quarantined = bool(rev.original_is_quarantined)
            tc.integrity_status = "INVALID"
            tc.validation_detail = f"Rolled back revision #{rev.id}"
            tc.content_hash = compute_test_content_hash(tc)
            if tc.is_sample and tc.order_index == 0 and p.sample_output:
                p.sample_output = rev.original_expected_output

    if rev.finding_id:
        finding = db.get(TestIntegrityFinding, rev.finding_id)
        if finding:
            finding.repair_state = "rolled_back"
            finding.status = "INVALID"
            finding.updated_at = now

    rev.rolled_back_at = now
    rev.rolled_back_by = admin_id

    all_tcs = list(db.scalars(select(TestCase).where(TestCase.problem_id == p.id)).all())
    p.integrity_status = "INVALID"
    p.integrity_hash = compute_problem_integrity_hash(p, all_tcs)
    db.commit()

    rejudge_info = {"queued": 0}
    if rejudge_affected:
        rejudge_info = queue_targeted_rejudge_for_problem(
            db,
            p.id,
            repair_revision_id=rev.id,
            reason="repair_rollback",
            rejudged_by=admin_id,
        )

    return {
        "problem_id": p.id,
        "revision_id": rev.id,
        "rolled_back_at": now.isoformat(),
        "integrity_status": p.integrity_status,
        "rejudge": rejudge_info,
    }


def rejudge_submission_with_audit(
    db: Session,
    submission_id: int,
    *,
    repair_revision_id: Optional[int] = None,
    reason: str = "test_repair",
    rejudged_by: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Idempotently rejudge a single submission using existing scoring logic and log original verdict."""
    from .routers.submissions import _call_docker_judge

    s = db.get(Submission, submission_id)
    if not s:
        return None
    p = s.problem or db.get(Problem, s.problem_id)
    if not p:
        return None

    old_verdict = s.verdict
    old_score = s.score
    old_passed = s.passed_tests
    old_total = s.total_tests

    # Exclude quarantined tests when rejudging
    active_tests = [tc for tc in (p.test_cases or []) if not getattr(tc, "is_quarantined", False)]
    if not active_tests:
        active_tests = list(p.test_cases or [])

    res = _call_docker_judge(p, s.language, s.source_code, test_cases=active_tests, db=db)
    test_results = res.get("test_results", []) or []
    new_score, breakdown = evaluate_subtasks(p, active_tests, test_results)

    s.verdict = res.get("verdict", "RTE")
    s.verdict_source = "server"
    s.execution_time_ms = int(res.get("execution_time_ms", 0))
    s.passed_tests = int(res.get("passed_tests", 0))
    s.total_tests = int(res.get("total_tests", len(active_tests)))
    s.score = new_score
    s.subtask_results = json.dumps(breakdown, ensure_ascii=False) if breakdown else None

    log = SubmissionRejudgeLog(
        submission_id=s.id,
        problem_id=p.id,
        repair_revision_id=repair_revision_id,
        reason=reason,
        old_verdict=old_verdict,
        new_verdict=s.verdict,
        old_score=old_score,
        new_score=s.score,
        old_passed_tests=old_passed,
        new_passed_tests=s.passed_tests,
        old_total_tests=old_total,
        new_total_tests=s.total_tests,
        rejudged_by=rejudged_by,
    )
    db.add(log)
    db.commit()
    db.refresh(s)
    return {
        "submission_id": s.id,
        "old_verdict": old_verdict,
        "new_verdict": s.verdict,
        "old_score": old_score,
        "new_score": s.score,
    }


def queue_targeted_rejudge_for_problem(
    db: Session,
    problem_id: int,
    *,
    repair_revision_id: Optional[int] = None,
    reason: str = "test_repair",
    rejudged_by: Optional[int] = None,
    synchronous: bool = False,
) -> Dict[str, Any]:
    """Queue (or run synchronously in tests/admin action) targeted rejudging of all submissions for a problem."""
    import threading
    from .database import SessionLocal

    sub_ids = list(
        db.scalars(
            select(Submission.id)
            .where(Submission.problem_id == problem_id)
            .order_by(Submission.id.asc())
        ).all()
    )
    if not sub_ids:
        return {"queued": 0, "submission_ids": [], "completed": 0}

    if not has_active_judge_configured(db):
        return {"queued": 0, "submission_ids": sub_ids, "deferred_judge_offline": True}

    if synchronous:
        results = []
        for sid in sub_ids:
            try:
                r = rejudge_submission_with_audit(
                    db,
                    sid,
                    repair_revision_id=repair_revision_id,
                    reason=reason,
                    rejudged_by=rejudged_by,
                )
                if r:
                    results.append(r)
            except Exception:
                continue
        return {"queued": len(sub_ids), "completed": len(results), "results": results}

    def _bg_rejudge() -> None:
        bg_db = SessionLocal()
        try:
            for sid in sub_ids:
                wait_for_contestant_priority(max_wait_sec=5.0, check_vps=False)
                try:
                    rejudge_submission_with_audit(
                        bg_db,
                        sid,
                        repair_revision_id=repair_revision_id,
                        reason=reason,
                        rejudged_by=rejudged_by,
                    )
                except Exception:
                    continue
        finally:
            bg_db.close()

    threading.Thread(target=_bg_rejudge, daemon=True, name=f"rejudge-p{problem_id}").start()
    return {"queued": len(sub_ids), "submission_ids": sub_ids}


# ---------------------------------------------------------------------------
# Persistent Job Enqueueing & Deduplication
# ---------------------------------------------------------------------------
def enqueue_validation_job(
    db: Session,
    problem_id: int,
    *,
    trigger: str = "manual",
    auto_repair: bool = False,
    requested_by: Optional[int] = None,
    force: bool = False,
) -> Optional[TestValidationJob]:
    """Create a persistent validation job, deduplicating active jobs for the same version hash."""
    p = db.get(Problem, problem_id)
    if not p:
        return None
    tcs = list(db.scalars(select(TestCase).where(TestCase.problem_id == p.id)).all())
    vhash = compute_problem_integrity_hash(p, tcs)

    # Skip redundant background job when already verified at exact same version hash
    if not force and p.integrity_hash == vhash and p.integrity_status == "VERIFIED":
        return None

    # Deduplicate any active (pending / running / retry_wait) job for the same problem & version hash
    existing = db.scalar(
        select(TestValidationJob).where(
            TestValidationJob.problem_id == p.id,
            TestValidationJob.version_hash == vhash,
            TestValidationJob.status.in_(["pending", "running", "retry_wait"]),
        )
    )
    if existing:
        if auto_repair and not existing.auto_repair:
            existing.auto_repair = True
            existing.updated_at = datetime.utcnow()
            db.commit()
        return existing

    now = datetime.utcnow()
    job = TestValidationJob(
        problem_id=p.id,
        trigger=trigger,
        status="pending",
        version_hash=vhash,
        auto_repair=bool(auto_repair),
        attempts=0,
        max_attempts=5,
        requested_by=requested_by,
        created_at=now,
        updated_at=now,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def maybe_enqueue_on_mutation(
    db: Session,
    problem_id: int,
    *,
    trigger: str,
    requested_by: Optional[int] = None,
) -> Optional[TestValidationJob]:
    """Event hook called when tests/statements/solutions/checkers change.

    Only queues automatic validation if global `auto_test_validation` is enabled.
    """
    if not is_auto_test_validation_enabled(db):
        return None
    return enqueue_validation_job(
        db,
        problem_id,
        trigger=trigger,
        auto_repair=True,
        requested_by=requested_by,
        force=False,
    )


def process_single_validation_job(db: Session, job_id: int) -> Dict[str, Any]:
    """Execute one persistent TestValidationJob with bounded exponential backoff on judge offline."""
    job = db.get(TestValidationJob, job_id)
    if not job:
        return {"status": "missing"}
    if job.status in ("completed", "failed", "cancelled"):
        return {"status": job.status}

    now = datetime.utcnow()
    job.status = "running"
    job.attempts = int(job.attempts or 0) + 1
    job.started_at = now
    job.updated_at = now
    job.error_message = None
    db.commit()

    try:
        summary = validate_problem_tests(
            db,
            job.problem_id,
            job_id=job.id,
            auto_repair=bool(job.auto_repair),
            admin_id=job.requested_by,
            respect_contestant_priority=True,
        )
        job = db.get(TestValidationJob, job_id)
        if job:
            done_at = datetime.utcnow()
            job.status = "completed"
            job.summary_json = json.dumps(summary, ensure_ascii=False)
            job.finished_at = done_at
            job.updated_at = done_at
            job.next_retry_at = None
            db.commit()
        return {"status": "completed", "summary": summary}
    except JudgeOfflineError as e:
        job = db.get(TestValidationJob, job_id)
        if job:
            fail_at = datetime.utcnow()
            job.error_message = str(e)[:400]
            job.updated_at = fail_at
            if job.attempts >= (job.max_attempts or 5):
                job.status = "failed"
                job.finished_at = fail_at
                job.next_retry_at = None
            else:
                backoff_sec = min(30 * (2 ** max(0, job.attempts - 1)), 900)
                job.status = "retry_wait"
                job.next_retry_at = fail_at + timedelta(seconds=backoff_sec)
            db.commit()
        return {"status": job.status if job else "failed", "error": str(e)}
    except Exception as e:
        job = db.get(TestValidationJob, job_id)
        if job:
            fail_at = datetime.utcnow()
            job.error_message = str(e)[:400]
            job.updated_at = fail_at
            if job.attempts >= (job.max_attempts or 5):
                job.status = "failed"
                job.finished_at = fail_at
                job.next_retry_at = None
            else:
                backoff_sec = min(30 * (2 ** max(0, job.attempts - 1)), 900)
                job.status = "retry_wait"
                job.next_retry_at = fail_at + timedelta(seconds=backoff_sec)
            db.commit()
        return {"status": job.status if job else "failed", "error": str(e)}


def recover_interrupted_jobs(db: Session) -> int:
    """Reset any jobs left in `running` state from a prior crash/restart back to `pending`."""
    stuck = list(
        db.scalars(select(TestValidationJob).where(TestValidationJob.status == "running")).all()
    )
    now = datetime.utcnow()
    for job in stuck:
        job.status = "pending"
        job.updated_at = now
        job.error_message = "Resumed after backend restart"
    if stuck:
        db.commit()
    return len(stuck)


def queue_unverified_problems_incremental(
    db: Session,
    *,
    limit: int = 10,
    trigger: str = "periodic_audit",
) -> int:
    """Queue up to `limit` unverified or hash-drifted problems when Automatic Test Validation is enabled."""
    if not is_auto_test_validation_enabled(db):
        return 0
    probs = list(db.scalars(select(Problem).order_by(Problem.last_validated_at.asc().nullsfirst(), Problem.id.asc())).all())
    queued = 0
    for p in probs:
        if queued >= limit:
            break
        tcs = list(db.scalars(select(TestCase).where(TestCase.problem_id == p.id)).all())
        vhash = compute_problem_integrity_hash(p, tcs)
        needs_check = (p.integrity_status != "VERIFIED") or (p.integrity_hash != vhash)
        if not needs_check:
            continue
        job = enqueue_validation_job(db, p.id, trigger=trigger, auto_repair=True, force=False)
        if job:
            queued += 1
    return queued
