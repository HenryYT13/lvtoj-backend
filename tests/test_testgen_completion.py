"""Comprehensive regression tests for Exact 40-Test Default & Adaptive Completion Pipeline.

Covers all required scenarios:
1. Default test count = 40 single source of truth (config + API + backend service).
2. AI returns 5 tests per batch -> auto-completes across batches to exact 40 verified tests.
3. AI returns 39 tests -> auto-generates 1 additional valid test to reach exact 40 verified tests.
4. AI returns exactly 40 tests -> completes with exact 40 verified tests.
5. AI returns >40 tests (e.g. 52) -> selects exact 40 preserving samples & category coverage.
6. Duplicate and invalid tests are rejected, do not count toward 40, and replacements are generated.
7. Reference solution verification fails (syntax/RE or brute-force disagreement) -> FAILED, never VERIFIED.
8. Provider response is truncated mid-JSON -> partial valid tests recovered & completed to exact 40.
9. AI provider becomes unavailable -> retry_wait / incomplete preserving verified tests; resumable on recovery.
10. Backend restarts mid-generation -> recover_interrupted_testgen_jobs + worker resume preserving staged tests.
11. Administrator explicitly requests a different count (e.g. 12) & custom target_test_count respected by audit.
12. Existing working test set remains intact after failed/incomplete generation; atomic publish & contest staging.
13. Sandboxed programmatic generator (`generator_py`) executes only inside judge sandbox.
14. Admin permission enforcement on all testgen endpoints.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import os
import subprocess
import sys
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-bytes-long")
os.environ["DISABLE_TEST_INTEGRITY_WORKER"] = "1"

from app.auth import create_access_token, hash_password
from app.config import DEFAULT_TEST_COUNT
from app.database import SessionLocal
from app.main import app
from app.models import (
    Contest,
    ContestProblem,
    Problem,
    ProblemRevision,
    TestCase,
    TestGenerationJob,
    TestRepairRevision,
    User,
)
from app.test_integrity_worker import run_worker_tick
from app.testgen_service import (
    _recover_partial_tests_from_truncated_json,
    audit_incomplete_problems,
    create_or_get_testgen_job,
    generate_verified_tests_with_ai,
    process_testgen_job,
    publish_testgen_job,
    queue_incomplete_problems_for_completion,
    recover_interrupted_testgen_jobs,
    resolve_requested_test_count,
    resume_testgen_job,
)


SUM_STATEMENT = """
# Tổng hai số
Cho hai số nguyên dương $a, b$ ($1 \\le a, b \\le 10^9$). Tính $a + b$.

## Ví dụ
### Input
```
2 3
```
### Output
```
5
```
"""

REF_SUM_PY = """
import sys
data = sys.stdin.read().split()
a, b = int(data[0]), int(data[1])
print(a + b)
"""

BRUTE_SUM_PY = """
import sys
parts = list(map(int, sys.stdin.read().split()))
print(sum(parts[:2]))
"""

BAD_BRUTE_PY = """
import sys
parts = list(map(int, sys.stdin.read().split()))
print(parts[0] * parts[1] + 999)
"""

VALIDATOR_SUM_PY = """
import sys
parts = sys.stdin.read().split()
assert len(parts) == 2
a, b = int(parts[0]), int(parts[1])
assert 1 <= a <= 10**9 and 1 <= b <= 10**9
"""

CONSTRAINTS_SUM = {
    "token_count": 2,
    "min_value": 1,
    "max_value": 10**9,
}

CATEGORIES = ["basic", "boundary", "special", "random", "max_constraint", "anti_greedy"]


def _fake_judge_http(path: str, payload=None, *, method="POST", timeout=60, db=None, mode=None):
    """Deterministic local sandbox simulator matching judge worker /run and /judge contracts."""
    payload = payload or {}
    code = payload.get("source_code", "")

    if path == "/run":
        stdin_data = payload.get("stdin", "")
        p = subprocess.run(
            [sys.executable, "-c", code],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return {
            "status": "OK" if p.returncode == 0 else "RE",
            "exit_code": p.returncode,
            "stdout": p.stdout,
            "stderr": p.stderr,
        }

    if path == "/judge":
        tcs = payload.get("test_cases") or []
        try:
            compile(code, "<test>", "exec")
        except SyntaxError as e:
            return {
                "verdict": "CE",
                "execution_time_ms": 0,
                "passed_tests": 0,
                "total_tests": len(tcs),
                "compile_output": str(e),
                "test_results": [],
            }
        results = []
        passed = 0
        overall = "AC"
        for idx, tc in enumerate(tcs, 1):
            inp = tc.get("input_data", "")
            exp = (tc.get("expected_output", "") or "").strip()
            try:
                p = subprocess.run(
                    [sys.executable, "-c", code],
                    input=inp,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if p.returncode != 0:
                    v = "RTE"
                    out = p.stdout
                else:
                    out = p.stdout.strip()
                    v = "AC" if (not exp or out == exp) else "WA"
                if v == "AC":
                    passed += 1
                elif overall == "AC":
                    overall = v
                results.append({
                    "index": idx,
                    "verdict": v,
                    "time_ms": 5,
                    "output": out,
                    "stderr": p.stderr,
                })
            except subprocess.TimeoutExpired:
                if overall == "AC":
                    overall = "TLE"
                results.append({"index": idx, "verdict": "TLE", "output": "", "time_ms": 5000, "stderr": ""})
        return {
            "verdict": overall,
            "execution_time_ms": 5,
            "passed_tests": passed,
            "total_tests": len(tcs),
            "compile_output": "",
            "test_results": results,
        }

    raise AssertionError(f"Unexpected judge path: {path}")


def _make_pair(idx: int, *, is_sample: bool = False, cat: str = None):
    a = idx + 1
    b = (idx * 3) + 2
    return {
        "input_data": f"{a} {b}",
        "sample_expected_output": str(a + b) if is_sample else "WRONG_AI_OUTPUT_MUST_BE_IGNORED",
        "is_sample": is_sample,
        "category": cat or CATEGORIES[idx % len(CATEGORIES)],
        "note": f"case #{idx + 1}",
    }


def _spec_json(*, initial_tests=None, ref_py=REF_SUM_PY, brute_py=BRUTE_SUM_PY, validator_py=VALIDATOR_SUM_PY, generator_py=None):
    return json.dumps({
        "constraints": CONSTRAINTS_SUM,
        "validator_py": validator_py,
        "solution_py": ref_py,
        "brute_py": brute_py,
        "generator_py": generator_py,
        "tests": initial_tests if initial_tests is not None else [],
    })


@pytest.fixture(autouse=True)
def _clean_testgen_jobs_after_test():
    """Remove only jobs created by this test, in the isolated test database."""
    from app import config

    assert config.TEST_MODE, "Refusing job cleanup outside isolated pytest"
    with SessionLocal() as db:
        previous_ids = set(db.scalars(select(TestGenerationJob.id)).all())
    yield
    with SessionLocal() as db:
        stmt = delete(TestGenerationJob)
        if previous_ids:
            stmt = stmt.where(TestGenerationJob.id.not_in(previous_ids))
        db.execute(stmt)
        db.commit()


@contextmanager
def _mock_sandbox():
    with patch("app.test_integrity_service.call_judge_http", side_effect=_fake_judge_http), \
         patch("app.test_integrity_service.has_active_judge_configured", return_value=True), \
         patch("app.testgen_service.call_judge_http", side_effect=_fake_judge_http), \
         patch("app.testgen_service.has_active_judge_configured", return_value=True):
        yield


def _create_user(db, username: str, role: str = "user") -> User:
    u = db.scalar(select(User).where(User.username == username))
    if not u:
        u = User(
            username=username,
            password_hash=hash_password("Pass12345!"),
            display_name=username,
            role=role,
        )
        db.add(u)
        db.commit()
        db.refresh(u)
    return u


def _make_problem(db, code: str, num_tests: int = 5, target_test_count=None) -> Problem:
    existing = db.scalar(select(Problem).where(Problem.code == code))
    if existing:
        db.delete(existing)
        db.commit()
    p = Problem(
        code=code,
        title=f"Problem {code}",
        statement_md=SUM_STATEMENT,
        difficulty="easy",
        time_limit_ms=1000,
        memory_limit_mb=256,
        target_test_count=target_test_count,
    )
    p.test_cases = [
        TestCase(
            input_data=f"{i + 1} {i + 2}",
            expected_output=str(2 * i + 3),
            is_sample=(i == 0),
            order_index=i,
            integrity_status="VERIFIED",
        )
        for i in range(num_tests)
    ]
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


# ---------------------------------------------------------------------------
# 1. Single source of truth for default = 40 & admin permissions
# ---------------------------------------------------------------------------
def test_default_40_config_and_permissions():
    assert DEFAULT_TEST_COUNT == 40
    assert resolve_requested_test_count(None) == (40, False)
    assert resolve_requested_test_count(40) == (40, False)
    assert resolve_requested_test_count(12) == (12, True)
    assert resolve_requested_test_count(None, "Hãy tạo 15 test biên") == (15, True)

    db = SessionLocal()
    try:
        admin = _create_user(db, "tg_admin_user", role="admin")
        student = _create_user(db, "tg_student_user", role="user")
        admin.active_session_token = "tg-admin-jti"
        student.active_session_token = "tg-student-jti"
        db.commit()
        admin_tok = create_access_token(admin, jti="tg-admin-jti")
        student_tok = create_access_token(student, jti="tg-student-jti")
    finally:
        db.close()

    client = TestClient(app)
    r_unauth = client.get("/api/problems/testgen/config")
    assert r_unauth.status_code in (401, 403)

    r_student = client.get("/api/problems/testgen/config", headers={"Authorization": f"Bearer {student_tok}"})
    assert r_student.status_code == 403

    r_admin = client.get("/api/problems/testgen/config", headers={"Authorization": f"Bearer {admin_tok}"})
    assert r_admin.status_code == 200
    cfg = r_admin.json()
    assert cfg["default_test_count"] == 40
    assert cfg["max_test_count"] >= 40

    r_audit_student = client.get(
        "/api/admin/test-integrity/testgen/audit-incomplete",
        headers={"Authorization": f"Bearer {student_tok}"},
    )
    assert r_audit_student.status_code == 403


# ---------------------------------------------------------------------------
# 2. Scenario: AI returns 5 tests per batch -> auto-completes to exact 40
# ---------------------------------------------------------------------------
def test_ai_returns_5_tests_auto_completes_to_40():
    cursor = {"i": 0, "calls": 0}

    def fake_ai(_prompt: str) -> str:
        cursor["calls"] += 1
        start = cursor["i"]
        batch = [_make_pair(start + k, is_sample=(start + k == 0)) for k in range(5)]
        cursor["i"] += 5
        if cursor["calls"] == 1:
            return _spec_json(initial_tests=batch)
        return json.dumps({"tests": batch})

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=fake_ai)

        assert res["requested_count"] == 40
        assert res["status"] == "completed"
        assert res["verification_status"] == "VERIFIED"
        assert res["verified_count"] == 40
        assert res["remaining_count"] == 0
        assert len(res["tests"]) == 40
        assert cursor["calls"] == 8  # 8 batches * 5 = 40
        # Verify expected outputs came from sandbox execution, NOT the fake AI string
        for t in res["tests"]:
            a, b = map(int, t["input_data"].split())
            assert t["expected_output"].strip() == str(a + b)
            assert t["integrity_status"] == "VERIFIED"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. Scenario: AI returns 39 tests -> auto-generates 1 additional test to 40
# ---------------------------------------------------------------------------
def test_ai_returns_39_tests_generates_1_more_to_40():
    calls = {"n": 0}

    def fake_ai(_prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return _spec_json(initial_tests=[_make_pair(i, is_sample=(i == 0)) for i in range(39)])
        return json.dumps({"tests": [_make_pair(999)]})

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=fake_ai)

        assert calls["n"] == 2
        assert res["status"] == "completed"
        assert res["verification_status"] == "VERIFIED"
        assert res["verified_count"] == 40
        assert len(res["tests"]) == 40
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4. Scenario: AI returns exactly 40 tests -> completes cleanly at 40
# ---------------------------------------------------------------------------
def test_ai_returns_exact_40_tests():
    calls = {"n": 0}

    def fake_ai(_prompt: str) -> str:
        calls["n"] += 1
        return _spec_json(initial_tests=[_make_pair(i, is_sample=(i == 0)) for i in range(40)])

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=fake_ai)

        assert calls["n"] == 1
        assert res["status"] == "completed"
        assert res["verified_count"] == 40
        assert len(res["tests"]) == 40
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 14. Phase 2: Complexity-aware brute-force gating & timeout circuit breaker
# ---------------------------------------------------------------------------
def test_complexity_aware_brute_gating_and_circuit_breaker():
    from app.testgen_service import is_brute_eligible, _trip_brute_breaker

    # Small byte-length (13 bytes) but huge integer N = 10^12 -> MUST NOT run O(N) brute-force
    ok_large, reason_large = is_brute_eligible(
        "1000000000000",
        brute_domain={"max_n": 10000, "max_val": 10000, "max_tokens": 10},
    )
    assert ok_large is False
    assert "max_val" in reason_large

    # Small N = 50 -> eligible
    ok_small, _ = is_brute_eligible("50", brute_domain={"max_n": 10000, "max_val": 10000}, brute_hash="bhash_test")
    assert ok_small is True

    # Trip circuit breaker on N = 50 -> subsequent N >= 50 is skipped immediately
    _trip_brute_breaker("bhash_test", "50")
    ok_after_trip, reason_trip = is_brute_eligible(
        "100",
        brute_domain={"max_n": 10000, "max_val": 10000},
        brute_hash="bhash_test",
    )
    assert ok_after_trip is False
    assert "circuit_breaker" in reason_trip


# ---------------------------------------------------------------------------
# 15. Phase 2: Targeted AI self-repair on conflicting generator/validator
# ---------------------------------------------------------------------------
def test_targeted_ai_self_repair_fixes_conflicting_generator():
    calls = {"n": 0}

    def repair_ai(prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            # Initial spec has a buggy generator_py that produces negative numbers violating a >= 1
            bad_gen = "def generate_case(category, seed):\n    return f'-{seed} 5'\n"
            return _spec_json(initial_tests=[_make_pair(0, is_sample=True)], generator_py=bad_gen)
        # Targeted repair request receives REJECTION DIAGNOSTICS and fixes generator_py
        assert "REJECTION DIAGNOSTICS" in prompt
        good_gen = "def generate_case(category, seed):\n    return f'{seed + 10} {seed * 2 + 3}'\n"
        return json.dumps({"generator_py": good_gen})

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=repair_ai)

        assert res["status"] == "completed"
        assert res["verified_count"] == 40
        assert calls["n"] == 2  # 1 initial + 1 targeted repair
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 16. Phase 3: Persistent VerifiedGeneratorRegistry & 0-AI warm-cache reuse
# ---------------------------------------------------------------------------
def test_registry_lifecycle_warm_cache_zero_ai_and_invalidation():
    from app.models import VerifiedGeneratorRegistry
    from app.testgen_service import lookup_verified_generator

    gen_py = """
def generate_case(category, seed):
    return f"{seed * 11 + 2} {seed * 5 + 3}"
"""
    db = SessionLocal()
    try:
        db.execute(delete(VerifiedGeneratorRegistry))
        db.commit()

        # 1) Cold-cache run: completes 40/40 and promotes generator to VerifiedGeneratorRegistry
        with _mock_sandbox():
            cold_res = generate_verified_tests_with_ai(
                SUM_STATEMENT,
                db=db,
                ai_caller=lambda _p: _spec_json(initial_tests=[_make_pair(0, is_sample=True)], generator_py=gen_py),
            )
        assert cold_res["status"] == "completed"
        assert cold_res["verified_count"] == 40

        reg = lookup_verified_generator(db, SUM_STATEMENT)
        assert reg is not None
        assert reg.is_verified is True

        # 2) Warm-cache run: AI is mocked to RAISE if called -> must succeed with 0 AI calls!
        def forbid_ai(_prompt, **_kw):
            raise AssertionError("AI must NOT be called on a valid warm-cache registry hit!")

        with _mock_sandbox(), patch("app.testgen_service._invoke_ai_text", side_effect=forbid_ai):
            warm_job = create_or_get_testgen_job(db, statement_md=SUM_STATEMENT, count=40)
            warm_res = process_testgen_job(db, warm_job.id)
        assert warm_res["status"] == "completed"
        assert warm_res["verified_count"] == 40

        # 3) Statement modification invalidates incompatible registry entry
        assert lookup_verified_generator(db, SUM_STATEMENT + "\n<!-- changed -->") is None
    finally:
        db.execute(delete(VerifiedGeneratorRegistry))
        db.commit()
        db.close()


# ---------------------------------------------------------------------------
# 17. Automatic reference/brute-force disagreement repair
# ---------------------------------------------------------------------------
def test_automatic_solution_disagreement_repair():
    from app.models import VerifiedGeneratorRegistry
    calls = {"n": 0}
    gen_py = "def generate_case(category, seed):\n    return f'{seed + 1} {seed + 2}'\n"

    def repair_sol_ai(prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            # Initial spec has a buggy brute_py (BAD_BRUTE_PY)
            return _spec_json(
                initial_tests=[_make_pair(0, is_sample=True)],
                ref_py=REF_SUM_PY,
                brute_py=BAD_BRUTE_PY,
                generator_py=gen_py,
            )
        assert "FAILURE / DISAGREEMENT DIAGNOSTIC" in prompt
        return json.dumps({"solution_py": REF_SUM_PY, "brute_py": BRUTE_SUM_PY})

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=repair_sol_ai)
        assert res["status"] == "completed"
        assert res["verified_count"] == 40
        assert calls["n"] == 2
    finally:
        db.execute(delete(VerifiedGeneratorRegistry))
        db.commit()
        db.close()


# ---------------------------------------------------------------------------
# 5. Scenario: AI returns >40 tests (52) -> selects exact 40 preserving coverage
# ---------------------------------------------------------------------------
def test_ai_returns_more_than_40_selects_exact_40_preserving_coverage():
    def fake_ai(_prompt: str) -> str:
        tests = [_make_pair(i, is_sample=(i < 2), cat=CATEGORIES[i % len(CATEGORIES)]) for i in range(52)]
        return _spec_json(initial_tests=tests)

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=fake_ai)

        assert res["status"] == "completed"
        assert res["verified_count"] == 40
        assert len(res["tests"]) == 40
        # Sample cases preserved
        assert sum(1 for t in res["tests"] if t.get("is_sample")) == 2
        # All 6 coverage categories preserved
        present_cats = {t.get("category") for t in res["tests"]}
        assert set(CATEGORIES).issubset(present_cats)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 6. Scenario: Duplicates & invalid inputs are rejected and replaced until 40
# ---------------------------------------------------------------------------
def test_duplicates_and_invalid_tests_rejected_and_replaced():
    calls = {"n": 0}

    def fake_ai(_prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            mixed = [_make_pair(i, is_sample=(i == 0)) for i in range(30)]
            # Add 5 duplicates + 5 invalid inputs (out of constraint / malformed)
            mixed.extend([_make_pair(0), _make_pair(1), _make_pair(2), _make_pair(3), _make_pair(4)])
            mixed.extend([
                {"input": "-5 10", "output": "5", "category": "boundary"},       # violates a >= 1
                {"input": "0 0", "output": "0", "category": "boundary"},         # violates >= 1
                {"input": "1 2 3", "output": "6", "category": "special"},        # wrong token count
                {"input": "abc def", "output": "0", "category": "special"},      # non-integer
                {"input": "2000000000 5", "output": "0", "category": "max_constraint"},  # > 10^9
            ])
            return _spec_json(initial_tests=mixed)
        # Replacement batch providing 12 fresh distinct valid cases
        return json.dumps({"tests": [_make_pair(100 + k) for k in range(12)]})

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=fake_ai)

        assert res["status"] == "completed"
        assert res["verified_count"] == 40
        assert len(res["tests"]) == 40
        assert res["duplicate_count"] >= 5
        assert res["rejected_count"] >= 5
        # Every single returned test must be distinct and valid
        inputs = [t["input_data"].strip() for t in res["tests"]]
        assert len(set(inputs)) == 40
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 7. Scenario: Reference solution verification fails -> FAILED, never VERIFIED
# ---------------------------------------------------------------------------
def test_reference_solution_verification_failure():
    def fake_ai_disagree(_prompt: str) -> str:
        return _spec_json(
            initial_tests=[_make_pair(i) for i in range(10)],
            ref_py=REF_SUM_PY,
            brute_py=BAD_BRUTE_PY,
        )

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=fake_ai_disagree)

        assert res["status"] == "failed"
        assert res["verification_status"] != "VERIFIED"
        assert res["requires_admin_review"] is True
        assert res["verified_count"] == 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 8. Scenario: Truncated provider response -> partial recovery + batch completion
# ---------------------------------------------------------------------------
def test_truncated_provider_response_recovers_and_completes_to_40():
    # Direct unit check of partial JSON recovery
    truncated_payload = (
        '{"tests": ['
        '{"input": "1 2", "output": "3", "category": "basic"}, '
        '{"input": "3 4", "output": "7", "category": "basic"}, '
        '{"input": "5 6", "output": "11'  # truncated mid-string!
    )
    recovered = _recover_partial_tests_from_truncated_json(truncated_payload)
    assert len(recovered.get("tests", [])) == 2

    calls = {"n": 0}

    def fake_ai(_prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return _spec_json(initial_tests=[_make_pair(i, is_sample=(i == 0)) for i in range(20)])
        if calls["n"] == 2:
            # Return a truncated JSON array containing 12 complete items + 1 cut-off item
            good_items = ",".join(json.dumps(_make_pair(20 + k)) for k in range(12))
            return f'{{"tests": [{good_items}, {{"input": "99 100", "output": "199'
        return json.dumps({"tests": [_make_pair(50 + k) for k in range(10)]})

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=fake_ai)

        assert res["status"] == "completed"
        assert res["verified_count"] == 40
        assert len(res["tests"]) == 40
        assert calls["n"] == 3
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 9. Scenario: AI provider becomes unavailable -> retry_wait / incomplete & resume
# ---------------------------------------------------------------------------
def test_provider_unavailable_preserves_verified_and_resumes():
    calls = {"n": 0}

    def failing_after_first(_prompt: str):
        calls["n"] += 1
        if calls["n"] == 1:
            return _spec_json(initial_tests=[_make_pair(i, is_sample=(i == 0)) for i in range(15)])
        return None  # Provider offline / timeout

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res1 = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=failing_after_first)

        assert res1["status"] in ("retry_wait", "incomplete")
        assert res1["verification_status"] != "VERIFIED"
        assert res1["verified_count"] == 15
        assert res1["remaining_count"] == 25
        assert res1["can_resume"] is True

        # Provider comes back online -> resume completes remaining 25 tests without redoing first 15
        job_id = res1["job_id"]
        resume_testgen_job(db, job_id)
        batch_idx = {"k": 0}

        def recovered_ai(_prompt: str) -> str:
            start = 100 + batch_idx["k"] * 10
            batch_idx["k"] += 1
            return json.dumps({"tests": [_make_pair(start + j) for j in range(10)]})

        with _mock_sandbox():
            res2 = process_testgen_job(db, job_id, ai_caller=recovered_ai)

        assert res2["status"] == "completed"
        assert res2["verification_status"] == "VERIFIED"
        assert res2["verified_count"] == 40
        assert len(res2["tests"]) == 40
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 10. Scenario: Backend restarts during generation -> recovers & finishes to 40
# ---------------------------------------------------------------------------
def test_backend_restart_during_generation_recovers_and_completes():
    db = SessionLocal()
    try:
        # Simulate a job interrupted mid-run with 25 verified tests already persisted in SQLite
        job = create_or_get_testgen_job(db, statement_md=SUM_STATEMENT)
        persisted_25 = [
            {
                "input_data": f"{i + 1} {i + 2}",
                "expected_output": str(2 * i + 3),
                "is_sample": (i == 0),
                "note": f"staged #{i + 1}",
                "category": CATEGORIES[i % len(CATEGORIES)],
                "subtask": None,
                "integrity_status": "VERIFIED",
                "validation_detail": "Verified",
            }
            for i in range(25)
        ]
        import hashlib
        hashes = [hashlib.sha256(f"{i + 1} {i + 2}".encode()).hexdigest() for i in range(25)]
        job.status = "running"
        job.verified_count = 25
        job.remaining_count = 15
        job.reference_solution_code = REF_SUM_PY
        job.brute_solution_code = BRUTE_SUM_PY
        job.validator_code = VALIDATOR_SUM_PY
        job.constraints_json = json.dumps(CONSTRAINTS_SUM)
        job.staged_tests_json = json.dumps(persisted_25)
        job.seen_hashes_json = json.dumps(hashes)
        db.commit()

        # Startup recovery finds the interrupted job
        recovered = recover_interrupted_testgen_jobs(db)
        assert recovered == 1
        db.refresh(job)
        assert job.status == "pending"
        assert job.verified_count == 25

        # Worker tick picks up the recovered job and finishes the remaining 15 tests
        batch_counter = {"c": 0}

        def fake_call_ai(_prompt: str, **_kwargs) -> str:
            start = 300 + batch_counter["c"] * 10
            batch_counter["c"] += 1
            return json.dumps({"tests": [_make_pair(start + k) for k in range(10)]})

        with _mock_sandbox(), \
             patch("app.testgen_service._invoke_ai_text", side_effect=fake_call_ai):
            did_work = run_worker_tick()

        assert did_work is True
        db.refresh(job)
        assert job.status == "completed"
        assert job.verified_count == 40
        assert job.remaining_count == 0
        final_staged = json.loads(job.staged_tests_json)
        assert len(final_staged) == 40
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 11. Scenario: Explicit administrator override & incomplete problem audit
# ---------------------------------------------------------------------------
def test_explicit_admin_override_and_incomplete_audit():
    def fake_ai(_prompt: str) -> str:
        return _spec_json(initial_tests=[_make_pair(i, is_sample=(i == 0)) for i in range(12)])

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, count=12, db=db, ai_caller=fake_ai)

        assert res["requested_count"] == 12
        assert res["explicit_override"] is True
        assert res["status"] == "completed"
        assert res["verified_count"] == 12
        assert len(res["tests"]) == 12

        # Create 2 problems: one with 5 tests (default target 40 -> incomplete)
        # and one with 12 tests + explicit target_test_count=12 (-> complete!)
        p_inc = _make_problem(db, "TG_AUDIT_INC", num_tests=5, target_test_count=None)
        p_custom = _make_problem(db, "TG_AUDIT_CUSTOM", num_tests=12, target_test_count=12)
        try:
            audit = audit_incomplete_problems(db)
            inc_codes = {item["code"] for item in audit["incomplete_problems"]}
            assert "TG_AUDIT_INC" in inc_codes
            assert "TG_AUDIT_CUSTOM" not in inc_codes

            queued = queue_incomplete_problems_for_completion(db, limit=500)
            assert queued["queued_count"] >= 1
            # Verify existing 5 tests were preserved in the queued job
            inc_job = db.scalar(
                select(TestGenerationJob).where(TestGenerationJob.problem_id == p_inc.id)
            )
            assert inc_job is not None
            assert inc_job.requested_count == 40
            # These are candidates only; the new pipeline rechecks them before counting.
            assert inc_job.verified_count == 0
            assert inc_job.remaining_count == 40
            pending = json.loads(inc_job.staged_tests_json)
            assert len(pending) == 5
            assert all(t["integrity_status"] == "UNVERIFIED" for t in pending)
            assert {t["input_data"] for t in pending} == {t.input_data for t in p_inc.test_cases}
            assert len(p_inc.test_cases) == 5
        finally:
            db.delete(p_inc)
            db.delete(p_custom)
            db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 12. Scenario: Existing tests stay intact after failed gen; atomic publish & contest staging
# ---------------------------------------------------------------------------
def test_existing_tests_intact_on_failure_and_atomic_publish_with_contest_staging():
    db = SessionLocal()
    p = _make_problem(db, "TG_SAFE_PUB", num_tests=6)
    contest = None
    try:
        orig_inputs = [tc.input_data for tc in p.test_cases]

        # 1) Failed/incomplete generation MUST NOT modify existing working test cases
        def fail_ai(_prompt: str):
            return _spec_json(initial_tests=[_make_pair(0)], ref_py=REF_SUM_PY, brute_py=BAD_BRUTE_PY)

        with _mock_sandbox():
            failed_res = generate_verified_tests_with_ai(
                SUM_STATEMENT, db=db, problem_id=p.id, ai_caller=fail_ai
            )

        assert failed_res["status"] == "failed"
        with pytest.raises(ValueError):
            publish_testgen_job(db, failed_res["job_id"], problem_id=p.id)

        db.expire_all()
        p_after_fail = db.get(Problem, p.id)
        assert [tc.input_data for tc in p_after_fail.test_cases] == orig_inputs

        # 2) Attach problem to an active official contest -> publish requires explicit approval
        now = datetime.utcnow()
        contest = Contest(
            code="TG_OFFICIAL_C",
            title="Official Contest TG",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            is_public=True,
        )
        db.add(contest)
        db.flush()
        db.add(ContestProblem(contest_id=contest.id, problem_id=p.id, order_index=0, points=100.0))
        db.commit()

        def ok_40_ai(_prompt: str):
            return _spec_json(initial_tests=[_make_pair(500 + i, is_sample=(i == 0)) for i in range(40)])

        with _mock_sandbox():
            ok_res = generate_verified_tests_with_ai(
                SUM_STATEMENT, db=db, problem_id=p.id, ai_caller=ok_40_ai
            )

        assert ok_res["status"] == "completed"
        assert ok_res["verified_count"] == 40

        # Blocked without contest approval
        with pytest.raises(PermissionError):
            publish_testgen_job(db, ok_res["job_id"], problem_id=p.id, approve_contest_changes=False)

        db.expire_all()
        assert len(db.get(Problem, p.id).test_cases) == 6  # Still untouched!

        # Approved publish succeeds atomically & writes rollback snapshots
        pub = publish_testgen_job(
            db, ok_res["job_id"], problem_id=p.id, approve_contest_changes=True, rejudge_affected=False
        )
        assert pub["published"] is True
        assert pub["published_count"] == 40
        assert pub["previous_count"] == 6

        db.expire_all()
        p_final = db.get(Problem, p.id)
        assert len(p_final.test_cases) == 40
        assert p_final.integrity_status == "VERIFIED"
        rev = db.scalar(select(ProblemRevision).where(ProblemRevision.problem_id == p.id))
        rep = db.scalar(select(TestRepairRevision).where(TestRepairRevision.problem_id == p.id))
        assert rev is not None and rep is not None
    finally:
        if contest:
            db.execute(delete(ContestProblem).where(ContestProblem.contest_id == contest.id))
            db.delete(contest)
        db.execute(delete(TestRepairRevision).where(TestRepairRevision.problem_id == p.id))
        db.execute(delete(ProblemRevision).where(ProblemRevision.problem_id == p.id))
        db.delete(p)
        db.commit()
        db.close()


# ---------------------------------------------------------------------------
# 13. Scenario: Programmatic generator_py runs in sandbox to reach 40
# ---------------------------------------------------------------------------
def test_programmatic_generator_in_sandbox_completes_40():
    gen_py = """
def generate_case(category, seed):
    a = seed * 10 + 1
    b = seed * 7 + 3
    return f"{a} {b}"
"""
    calls = {"n": 0}

    def fake_ai(_prompt: str) -> str:
        calls["n"] += 1
        # Only 5 direct tests + programmatic generator producing 35 more -> 40 total in 1 AI call!
        return _spec_json(
            initial_tests=[_make_pair(i, is_sample=(i == 0)) for i in range(5)],
            generator_py=gen_py,
        )

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=fake_ai)

        assert calls["n"] == 1
        assert res["status"] == "completed"
        assert res["verified_count"] == 40
        assert len(res["tests"]) == 40
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 14. Phase 2: Complexity-aware brute-force gating & timeout circuit breaker
# ---------------------------------------------------------------------------
def test_complexity_aware_brute_gating_and_circuit_breaker():
    from app.testgen_service import is_brute_eligible, _trip_brute_breaker

    # Small byte-length (13 bytes) but huge integer N = 10^12 -> MUST NOT run O(N) brute-force
    ok_large, reason_large = is_brute_eligible(
        "1000000000000",
        brute_domain={"max_n": 10000, "max_val": 10000, "max_tokens": 10},
    )
    assert ok_large is False
    assert "max_val" in reason_large

    # Small N = 50 -> eligible
    ok_small, _ = is_brute_eligible("50", brute_domain={"max_n": 10000, "max_val": 10000}, brute_hash="bhash_test")
    assert ok_small is True

    # Trip circuit breaker on N = 50 -> subsequent N >= 50 is skipped immediately
    _trip_brute_breaker("bhash_test", "50")
    ok_after_trip, reason_trip = is_brute_eligible(
        "100",
        brute_domain={"max_n": 10000, "max_val": 10000},
        brute_hash="bhash_test",
    )
    assert ok_after_trip is False
    assert "circuit_breaker" in reason_trip


# ---------------------------------------------------------------------------
# 15. Phase 2: Targeted AI self-repair on conflicting generator/validator
# ---------------------------------------------------------------------------
def test_targeted_ai_self_repair_fixes_conflicting_generator():
    calls = {"n": 0}

    def repair_ai(prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            # Initial spec has a buggy generator_py that produces negative numbers violating a >= 1
            bad_gen = "def generate_case(category, seed):\n    return f'-{seed} 5'\n"
            return _spec_json(initial_tests=[_make_pair(0, is_sample=True)], generator_py=bad_gen)
        # Targeted repair request receives REJECTION DIAGNOSTICS and fixes generator_py
        assert "REJECTION DIAGNOSTICS" in prompt
        good_gen = "def generate_case(category, seed):\n    return f'{seed + 10} {seed * 2 + 3}'\n"
        return json.dumps({"generator_py": good_gen})

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=repair_ai)

        assert res["status"] == "completed"
        assert res["verified_count"] == 40
        assert calls["n"] == 2  # 1 initial + 1 targeted repair
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 16. Phase 3: Persistent VerifiedGeneratorRegistry & 0-AI warm-cache reuse
# ---------------------------------------------------------------------------
def test_registry_lifecycle_warm_cache_zero_ai_and_invalidation():
    from app.models import VerifiedGeneratorRegistry
    from app.testgen_service import lookup_verified_generator

    gen_py = """
def generate_case(category, seed):
    return f"{seed * 11 + 2} {seed * 5 + 3}"
"""
    db = SessionLocal()
    try:
        db.execute(delete(VerifiedGeneratorRegistry))
        db.commit()

        # 1) Cold-cache run: completes 40/40 and promotes generator to VerifiedGeneratorRegistry
        with _mock_sandbox():
            cold_res = generate_verified_tests_with_ai(
                SUM_STATEMENT,
                db=db,
                ai_caller=lambda _p: _spec_json(initial_tests=[_make_pair(0, is_sample=True)], generator_py=gen_py),
            )
        assert cold_res["status"] == "completed"
        assert cold_res["verified_count"] == 40

        reg = lookup_verified_generator(db, SUM_STATEMENT)
        assert reg is not None
        assert reg.is_verified is True

        # 2) Warm-cache run: AI is mocked to RAISE if called -> must succeed with 0 AI calls!
        def forbid_ai(_prompt, **_kw):
            raise AssertionError("AI must NOT be called on a valid warm-cache registry hit!")

        with _mock_sandbox(), patch("app.testgen_service._invoke_ai_text", side_effect=forbid_ai):
            warm_job = create_or_get_testgen_job(db, statement_md=SUM_STATEMENT, count=40)
            warm_res = process_testgen_job(db, warm_job.id)
        assert warm_res["status"] == "completed"
        assert warm_res["verified_count"] == 40

        # 3) Statement modification invalidates incompatible registry entry
        assert lookup_verified_generator(db, SUM_STATEMENT + "\n<!-- changed -->") is None
    finally:
        db.execute(delete(VerifiedGeneratorRegistry))
        db.commit()
        db.close()


# ---------------------------------------------------------------------------
# 17. Automatic reference/brute-force disagreement repair
# ---------------------------------------------------------------------------
def test_automatic_solution_disagreement_repair():
    from app.models import VerifiedGeneratorRegistry
    calls = {"n": 0}
    gen_py = "def generate_case(category, seed):\n    return f'{seed + 1} {seed + 2}'\n"

    def repair_sol_ai(prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            # Initial spec has a buggy brute_py (BAD_BRUTE_PY)
            return _spec_json(
                initial_tests=[_make_pair(0, is_sample=True)],
                ref_py=REF_SUM_PY,
                brute_py=BAD_BRUTE_PY,
                generator_py=gen_py,
            )
        assert "FAILURE / DISAGREEMENT DIAGNOSTIC" in prompt
        return json.dumps({"solution_py": REF_SUM_PY, "brute_py": BRUTE_SUM_PY})

    db = SessionLocal()
    try:
        with _mock_sandbox():
            res = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=repair_sol_ai)
        assert res["status"] == "completed"
        assert res["verified_count"] == 40
        assert calls["n"] == 2
    finally:
        db.execute(delete(VerifiedGeneratorRegistry))
        db.commit()
        db.close()



def test_large_only_completion_batch_uses_prior_differential_evidence():
    calls = 0

    def provider(_prompt):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _spec_json(initial_tests=[_make_pair(i) for i in range(39)])
        return json.dumps({"tests": [{"input_data": "1000000000 999999999", "category": "max_constraint"}]})

    db = SessionLocal()
    try:
        with _mock_sandbox():
            result = generate_verified_tests_with_ai(SUM_STATEMENT, db=db, ai_caller=provider)
        assert calls == 2
        assert result["status"] == "completed"
        assert result["verified_count"] == 40
        large = next(t for t in result["tests"] if t["input_data"] == "1000000000 999999999")
        assert large["expected_output"] == "1999999999"
        assert "outside safe domain" in large["validation_detail"]
    finally:
        db.close()


def test_large_only_batch_without_prior_evidence_is_not_verified():
    from app.testgen_service import verify_and_build_generated_tests

    db = SessionLocal()
    try:
        with _mock_sandbox():
            result = verify_and_build_generated_tests({
                "constraints_json": json.dumps(CONSTRAINTS_SUM),
                "validator_py": VALIDATOR_SUM_PY,
                "solution_py": REF_SUM_PY,
                "brute_py": BRUTE_SUM_PY,
                "inputs": [{"input_data": "1000000000 999999999"}],
            }, count=1, db=db)
        assert result["verified_count"] == 0
        assert not result["brute_verified"]
        assert result["verification_status"] != "VERIFIED"
    finally:
        db.close()


def test_duplicate_only_generator_round_does_not_stop_local_replenishment():
    db = SessionLocal()
    gen = "def generate_case(category, seed):\n    return '1 2'\n"
    try:
        with _mock_sandbox(), patch(
            "app.testgen_service._run_programmatic_generator_in_sandbox",
            side_effect=[[_make_pair(0)], [_make_pair(i) for i in range(1, 40)]],
        ) as local:
            result = generate_verified_tests_with_ai(
                SUM_STATEMENT, db=db,
                ai_caller=lambda _p: _spec_json(initial_tests=[_make_pair(0)], generator_py=gen),
            )
        assert local.call_count == 2
        assert result["status"] == "completed" and result["verified_count"] == 40
    finally:
        db.close()


def test_preserved_unverified_outputs_are_recomputed_before_counting():
    db = SessionLocal()
    p = _make_problem(db, "TG_RECHECK_LEGACY", num_tests=2)
    try:
        p.test_cases[0].integrity_status = "UNVERIFIED"
        p.test_cases[0].expected_output = "999999"
        db.commit()
        job = create_or_get_testgen_job(db, statement_md=SUM_STATEMENT, count=4,
                                       problem_id=p.id, preserve_existing_tests=True)
        assert job.verified_count == 0
        with _mock_sandbox():
            result = process_testgen_job(db, job.id, ai_caller=lambda _p: _spec_json(
                initial_tests=[_make_pair(100), _make_pair(101)]))
        assert result["status"] == "completed"
        assert result["verified_count"] == 4
        assert any(t["input_data"] == "1 2" and t["expected_output"] == "3" for t in result["tests"])
        # Generation does not mutate the live suite; publication is separate.
        assert db.get(Problem, p.id).test_cases[0].expected_output == "999999"
    finally:
        db.execute(delete(TestGenerationJob))
        db.delete(p)
        db.commit()
        db.close()


def test_statement_table_samples_override_model_sample_hints():
    statement = SUM_STATEMENT + "\n| SUM.INP | SUM.OUT |\n| --- | --- |\n| 1 2 | 3 |\n"
    db = SessionLocal()
    try:
        with _mock_sandbox():
            result = generate_verified_tests_with_ai(
                statement, count=2, db=db,
                ai_caller=lambda _p: _spec_json(initial_tests=[
                    {"input_data": "1 2", "is_sample": True, "sample_expected_output": "999"},
                    _make_pair(10),
                ]),
            )
        assert result["status"] == "completed"
        assert next(t for t in result["tests"] if t["input_data"] == "1 2")["expected_output"] == "3"
    finally:
        db.close()
