"""Comprehensive regression and integration tests for Test Case Integrity & Automated Validation.

Covers:
1. PAL Test #37 incident (8 / 12321 45654 78987 101 111 222 333 4444: stored '7 4444' -> verified '8 78987').
2. Correct vs incorrect expected outputs.
3. Invalid inputs (constraint violation & element count mismatch -> quarantined, never blindly rewritten).
4. Integer overflow in reference solution caught via brute-force differential testing.
5. Reference vs brute-force disagreement (refuses auto-repair, requires admin review).
6. Judge offline (retry_wait + exponential backoff, never marks VERIFIED) and recovery.
7. Backend restart recovery of interrupted `running` validation jobs.
8. Duplicate job deduplication and version-hash caching.
9. Targeted idempotent rejudging with SubmissionRejudgeLog preservation (never deletes submissions).
10. Active/finalized official contest staging & explicit admin approval requirement.
11. Special checkers (multiple valid outputs) and floating-point tolerance checkers.
12. Transactional rollback of applied repairs.
13. Admin permission enforcement & non-exposure of reference solutions / hidden tests.
14. Disabled vs enabled global `auto_test_validation` toggle.
15. Fixed test generation pipeline (sandbox verification, input rejection, no AI output trust).
"""

from datetime import datetime, timedelta
import io
import json
import os
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-bytes-long")
os.environ["DISABLE_TEST_INTEGRITY_WORKER"] = "1"

from app.database import SessionLocal
from app.main import app
from app.models import (
    Contest,
    ContestProblem,
    Problem,
    Submission,
    SubmissionRejudgeLog,
    TestCase,
    TestIntegrityFinding,
    TestRepairRevision,
    TestValidationJob,
    User,
)
from app.auth import create_access_token, hash_password
from app.test_integrity_service import (
    JudgeOfflineError,
    enqueue_validation_job,
    is_auto_test_validation_enabled,
    process_single_validation_job,
    recover_interrupted_jobs,
    set_auto_test_validation_enabled,
    validate_problem_tests,
)
from app.test_integrity_worker import run_worker_tick
from app.testgen_service import verify_and_build_generated_tests


# ---------------------------------------------------------------------------
# Local deterministic sandbox simulator (mocks judge_pool.call_judge_http ONLY
# in unit tests so we execute real Python reference/brute/validator/checker code
# with exact judge payload/response contracts without needing an external worker).
# ---------------------------------------------------------------------------
def _fake_judge_http(path: str, payload=None, *, method="POST", timeout=60, db=None, mode=None):
    payload = payload or {}
    code = payload.get("source_code", "")
    lang = payload.get("language", "python3")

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
                v = "AC" if out == exp else "WA"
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
        return {
            "verdict": overall,
            "execution_time_ms": 5,
            "passed_tests": passed,
            "total_tests": len(tcs),
            "compile_output": "",
            "test_results": results,
        }
    raise RuntimeError(f"Unexpected judge path: {path}")


def _make_user(db, username: str, role: str = "student"):
    import uuid
    u = db.query(User).filter(User.username == username).first()
    jti = uuid.uuid4().hex
    if not u:
        u = User(
            username=username,
            password_hash=hash_password("Pass1234!"),
            role=role,
            is_approved=True,
            active_session_token=jti,
        )
        db.add(u)
    else:
        u.active_session_token = jti
    db.commit()
    db.refresh(u)
    token = create_access_token(u, jti=jti)
    return u, {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client_and_users():
    db = SessionLocal()
    try:
        admin, admin_hdr = _make_user(db, "ti_admin_test", "admin")
        student, student_hdr = _make_user(db, "ti_student_test", "student")
        set_auto_test_validation_enabled(db, False, updated_by=admin.id)
        yield TestClient(app), admin, admin_hdr, student, student_hdr
    finally:
        set_auto_test_validation_enabled(db, False)
        db.close()


PAL_REF_CODE = """
import sys
toks = sys.stdin.read().split()
n = int(toks[0])
arr = toks[1:1+n]
pals = [int(x) for x in arr if x == x[::-1]]
if pals:
    print(f"{len(pals)} {max(pals)}")
else:
    print("0 -1")
"""

PAL_BRUTE_CODE = """
import sys
data = sys.stdin.read().split()
n = int(data[0])
cnt = 0
best = -1
for i in range(1, n + 1):
    s = data[i]
    rev = ''
    for ch in s:
        rev = ch + rev
    if s == rev:
        cnt += 1
        v = int(s)
        if v > best:
            best = v
print(cnt, best)
"""

PAL_VALIDATOR_CODE = """
def validate(input_data):
    toks = input_data.split()
    if not toks:
        return False, "Empty input"
    n = int(toks[0])
    if n < 1 or n > 200000:
        return False, f"N={n} out of range [1, 200000]"
    if len(toks) - 1 != n:
        return False, f"Expected {n} elements, found {len(toks) - 1}"
    for x in toks[1:]:
        v = int(x)
        if v < 1 or v > 10**18:
            return False, f"Element {v} out of range [1, 10^18]"
    return True, "ok"
"""


# ---------------------------------------------------------------------------
# 1. PAL Test #37 Regression + Rejudge + Audit Log + Rollback
# ---------------------------------------------------------------------------
def test_pal_test37_incident_detect_repair_rejudge_and_rollback(client_and_users):
    client, admin, admin_hdr, student, student_hdr = client_and_users
    db = SessionLocal()
    try:
        p = Problem(
            code="PAL_REG37",
            title="Số đối xứng (PAL Regression)",
            statement_md="Count palindromes and find maximum.",
            is_public=True,
            points=100.0,
            reference_solution_code=PAL_REF_CODE,
            reference_solution_lang="python3",
            brute_solution_code=PAL_BRUTE_CODE,
            brute_solution_lang="python3",
            validator_code=PAL_VALIDATOR_CODE,
            checker_type="exact",
        )
        p.test_cases = [
            TestCase(
                input_data="7\n11 23 121 456 9889 10 77",
                expected_output="4 9889",
                is_sample=True,
                order_index=0,
            ),
            TestCase(
                input_data="8\n12321 45654 78987 101 111 222 333 4444",
                expected_output="7 4444",  # Confirmed incident! Correct output is "8 78987"
                is_sample=False,
                order_index=36,
            ),
        ]
        db.add(p)
        db.commit()
        db.refresh(p)
        pid = p.id
        tc37_id = p.test_cases[1].id

        # Simulate contestant submitting a logically correct solution that got WA due to bad test #37
        sub = Submission(
            user_id=student.id,
            problem_id=pid,
            language="python3",
            source_code=PAL_REF_CODE,
            verdict="WA",
            verdict_source="server",
            execution_time_ms=10,
            passed_tests=1,
            total_tests=2,
            score=50.0,
        )
        db.add(sub)
        db.commit()
        sub_id = sub.id
    finally:
        db.close()

    with (
        patch("app.test_integrity_service.call_judge_http", side_effect=_fake_judge_http),
        patch("app.test_integrity_service.has_active_judge_configured", return_value=True),
        patch("app.routers.submissions.call_judge_http", side_effect=_fake_judge_http),
        patch("app.routers.submissions.has_active_judge_configured", return_value=True),
    ):
        # 1) Validate (dry-run, auto_repair=False)
        r_val = client.post(
            f"/api/admin/test-integrity/problems/{pid}/validate",
            json={"auto_repair": False, "force": True, "synchronous": True},
            headers=admin_hdr,
        )
        assert r_val.status_code == 200, r_val.text
        summary = r_val.json()["result"]["summary"]
        assert summary["status"] == "INVALID"
        assert summary["verified_tests"] == 1
        assert summary["invalid_tests"] == 1
        assert summary["brute_verified"] is True

        # 2) Preview proposed repairs
        r_prev = client.get(f"/api/admin/test-integrity/problems/{pid}/preview-repairs", headers=admin_hdr)
        assert r_prev.status_code == 200
        repairs = r_prev.json()["proposed_repairs"]
        assert len(repairs) == 1
        assert repairs[0]["issue_type"] == "wrong_output"
        assert repairs[0]["original_expected_output"] == "7 4444"
        assert repairs[0]["proposed_expected_output"] == "8 78987"
        assert repairs[0]["confidence"] >= 0.95

        # 3) Apply verified repair (without async rejudge, then run synchronous targeted rejudge)
        r_apply = client.post(
            f"/api/admin/test-integrity/problems/{pid}/apply-repairs",
            json={"rejudge_affected": False},
            headers=admin_hdr,
        )
        assert r_apply.status_code == 200
        apply_data = r_apply.json()
        assert apply_data["repaired_count"] == 1
        assert apply_data["integrity_status"] == "VERIFIED"
        rev_id = apply_data["revision_ids"][0]

        # Verify stored test case was repaired
        db = SessionLocal()
        try:
            tc37 = db.get(TestCase, tc37_id)
            assert tc37.expected_output == "8 78987"
            assert tc37.integrity_status == "VERIFIED"
        finally:
            db.close()

        # 4) Targeted idempotent rejudge twice -> submission becomes AC, original WA preserved in log
        r_rej1 = client.post(f"/api/admin/test-integrity/problems/{pid}/rejudge?synchronous=true", headers=admin_hdr)
        assert r_rej1.status_code == 200
        assert r_rej1.json()["completed"] == 1
        assert r_rej1.json()["results"][0]["old_verdict"] == "WA"
        assert r_rej1.json()["results"][0]["new_verdict"] == "AC"

        r_rej2 = client.post(f"/api/admin/test-integrity/problems/{pid}/rejudge?synchronous=true", headers=admin_hdr)
        assert r_rej2.status_code == 200
        assert r_rej2.json()["results"][0]["new_verdict"] == "AC"

        db = SessionLocal()
        try:
            s_after = db.get(Submission, sub_id)
            assert s_after is not None  # Never deleted
            assert s_after.verdict == "AC"
            assert s_after.score == 100.0
            logs = db.query(SubmissionRejudgeLog).filter(SubmissionRejudgeLog.submission_id == sub_id).all()
            assert len(logs) == 2
            assert logs[0].old_verdict == "WA" and logs[0].new_verdict == "AC"
        finally:
            db.close()

        # 5) Roll back repair -> restores original "7 4444"
        r_rb = client.post(
            f"/api/admin/test-integrity/problems/{pid}/rollback",
            json={"revision_id": rev_id, "rejudge_affected": False},
            headers=admin_hdr,
        )
        assert r_rb.status_code == 200
        db = SessionLocal()
        try:
            tc37 = db.get(TestCase, tc37_id)
            assert tc37.expected_output == "7 4444"
            rev = db.get(TestRepairRevision, rev_id)
            assert rev.rolled_back_at is not None
        finally:
            db.close()


# ---------------------------------------------------------------------------
# 2. Invalid Inputs Quarantined (Never Blindly Modified)
# ---------------------------------------------------------------------------
def test_invalid_inputs_are_quarantined_not_modified(client_and_users):
    client, admin, admin_hdr, _, _ = client_and_users
    db = SessionLocal()
    try:
        p = Problem(
            code="VAL_QUAR",
            title="Quarantine Test",
            statement_md="N elements in [1..100]",
            reference_solution_code=PAL_REF_CODE,
            validator_code=PAL_VALIDATOR_CODE,
            constraints_json=json.dumps({"array_first_token_is_count": True, "first_int_min": 1, "value_min": 1}),
        )
        p.test_cases = [
            TestCase(input_data="2\n11 22", expected_output="2 22", is_sample=True, order_index=0),
            TestCase(input_data="5\n11 22", expected_output="2 22", is_sample=False, order_index=1),  # count mismatch!
        ]
        db.add(p)
        db.commit()
        pid = p.id
        bad_tc_id = p.test_cases[1].id
    finally:
        db.close()

    with (
        patch("app.test_integrity_service.call_judge_http", side_effect=_fake_judge_http),
        patch("app.test_integrity_service.has_active_judge_configured", return_value=True),
    ):
        db = SessionLocal()
        try:
            summary = validate_problem_tests(db, pid, auto_repair=True)
            assert summary["invalid_tests"] == 1
            bad_tc = db.get(TestCase, bad_tc_id)
            assert bad_tc.is_quarantined is True
            assert bad_tc.input_data == "5\n11 22"  # Preserved untouched, NOT blindly edited
            finding = db.query(TestIntegrityFinding).filter(TestIntegrityFinding.test_case_id == bad_tc_id).first()
            assert finding.issue_type == "element_count_mismatch"
            assert finding.repair_state == "quarantined"
        finally:
            db.close()


# ---------------------------------------------------------------------------
# 3. Integer Overflow & Reference Disagreement Caught by Brute-Force
# ---------------------------------------------------------------------------
def test_integer_overflow_and_reference_disagreement_block_auto_repair(client_and_users):
    client, admin, admin_hdr, _, _ = client_and_users
    # Reference simulates 32-bit signed int wraparound!
    buggy_32bit_ref = """
import sys
a, b = map(int, sys.stdin.read().split())
s = (a + b) & 0xFFFFFFFF
if s >= 0x80000000:
    s -= 0x100000000
print(s)
"""
    exact_brute = """
import sys
a, b = map(int, sys.stdin.read().split())
print(a + b)
"""
    db = SessionLocal()
    try:
        p = Problem(
            code="OVF_TEST",
            title="Sum Overflow Check",
            reference_solution_code=buggy_32bit_ref,
            brute_solution_code=exact_brute,
        )
        p.test_cases = [
            TestCase(input_data="1 2", expected_output="3", is_sample=True, order_index=0),
            TestCase(input_data="2000000000 2000000000", expected_output="4000000000", is_sample=False, order_index=1),
        ]
        db.add(p)
        db.commit()
        pid = p.id
        tc_big_id = p.test_cases[1].id
    finally:
        db.close()

    with (
        patch("app.test_integrity_service.call_judge_http", side_effect=_fake_judge_http),
        patch("app.test_integrity_service.has_active_judge_configured", return_value=True),
    ):
        db = SessionLocal()
        try:
            summary = validate_problem_tests(db, pid, auto_repair=True)
            assert summary["brute_verified"] is False
            assert summary["auto_repaired"] == 0
            tc_big = db.get(TestCase, tc_big_id)
            assert tc_big.expected_output == "4000000000"  # NOT corrupted by buggy 32-bit ref!
            f = db.query(TestIntegrityFinding).filter(TestIntegrityFinding.test_case_id == tc_big_id).first()
            assert f is not None
            assert f.issue_type == "integer_overflow"
            assert f.proposed_expected_output is None
        finally:
            db.close()


# ---------------------------------------------------------------------------
# 4. Judge Offline -> Backoff Retry -> Recovery, Backend Restart, Deduplication
# ---------------------------------------------------------------------------
def test_judge_offline_recovery_restart_and_deduplication(client_and_users):
    client, admin, admin_hdr, _, _ = client_and_users
    db = SessionLocal()
    try:
        p = Problem(
            code="OFFLINE_REC",
            title="Offline Recovery",
            reference_solution_code="import sys\nprint(int(sys.stdin.read().strip()) * 2)",
        )
        p.test_cases = [TestCase(input_data="21", expected_output="42", is_sample=True, order_index=0)]
        db.add(p)
        db.commit()
        pid = p.id

        # Duplicate job prevention: same version hash returns same job
        j1 = enqueue_validation_job(db, pid, trigger="manual", force=True)
        j2 = enqueue_validation_job(db, pid, trigger="manual", force=True)
        assert j1 is not None and j2 is not None and j1.id == j2.id
        jid = j1.id
    finally:
        db.close()

    # Judge offline -> job moves to retry_wait, problem stays UNVERIFIED
    with patch("app.test_integrity_service.has_active_judge_configured", return_value=False):
        db = SessionLocal()
        try:
            res = process_single_validation_job(db, jid)
            assert res["status"] == "retry_wait"
            job = db.get(TestValidationJob, jid)
            assert job.attempts == 1
            assert job.next_retry_at is not None
            p = db.get(Problem, pid)
            assert p.integrity_status == "UNVERIFIED"  # NEVER marked VERIFIED without execution
        finally:
            db.close()

    # Simulate backend restart while job was `running`
    db = SessionLocal()
    try:
        job = db.get(TestValidationJob, jid)
        job.status = "running"
        db.commit()
        recovered = recover_interrupted_jobs(db)
        assert recovered >= 1
        db.refresh(job)
        assert job.status == "pending"
    finally:
        db.close()

    # Judge comes back online -> worker tick completes the resumed job
    with (
        patch("app.test_integrity_service.call_judge_http", side_effect=_fake_judge_http),
        patch("app.test_integrity_service.has_active_judge_configured", return_value=True),
        patch("app.test_integrity_worker.has_active_judge_configured", return_value=True),
    ):
        did_work = run_worker_tick(allow_periodic_enqueue=False)
        assert did_work is True
        db = SessionLocal()
        try:
            job = db.get(TestValidationJob, jid)
            assert job.status == "completed"
            p = db.get(Problem, pid)
            assert p.integrity_status == "VERIFIED"
            # Unchanged hash -> automatic enqueue skips redundant work
            j3 = enqueue_validation_job(db, pid, trigger="periodic_audit", force=False)
            assert j3 is None
        finally:
            db.close()


# ---------------------------------------------------------------------------
# 5. Official Contest Staging & Explicit Admin Approval
# ---------------------------------------------------------------------------
def test_official_contest_stages_repairs_and_requires_approval(client_and_users):
    client, admin, admin_hdr, _, _ = client_and_users
    db = SessionLocal()
    try:
        p = Problem(
            code="CON_STAGE",
            title="Contest Staged Problem",
            reference_solution_code=PAL_REF_CODE,
            brute_solution_code=PAL_BRUTE_CODE,
        )
        p.test_cases = [
            TestCase(input_data="1\n121", expected_output="1 121", is_sample=True, order_index=0),
            TestCase(input_data="2\n121 333", expected_output="1 121", is_sample=False, order_index=1),  # wrong
        ]
        db.add(p)
        db.flush()
        now = datetime.utcnow()
        import uuid
        suf = uuid.uuid4().hex[:6]
        c = Contest(
            code=f"OFFICIAL_{suf}",
            title="Official Contest 1",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
        )
        db.add(c)
        db.flush()
        db.add(ContestProblem(contest_id=c.id, problem_id=p.id, points=100.0, order_index=0))
        db.commit()
        pid = p.id
        tc_bad_id = p.test_cases[1].id
    finally:
        db.close()

    with (
        patch("app.test_integrity_service.call_judge_http", side_effect=_fake_judge_http),
        patch("app.test_integrity_service.has_active_judge_configured", return_value=True),
    ):
        # Even with auto_repair=True, active official contest MUST stage instead of mutating!
        db = SessionLocal()
        try:
            summary = validate_problem_tests(db, pid, auto_repair=True)
            assert summary["auto_repaired"] == 0
            assert summary["staged_contest"] == 1
            assert db.get(TestCase, tc_bad_id).expected_output == "1 121"
        finally:
            db.close()

        # Apply without approve_contest_changes -> HTTP 409 Conflict
        r_deny = client.post(
            f"/api/admin/test-integrity/problems/{pid}/apply-repairs",
            json={"approve_contest_changes": False, "rejudge_affected": False},
            headers=admin_hdr,
        )
        assert r_deny.status_code == 409

        # Apply with explicit approve_contest_changes=True -> succeeds
        r_ok = client.post(
            f"/api/admin/test-integrity/problems/{pid}/apply-repairs",
            json={"approve_contest_changes": True, "rejudge_affected": False},
            headers=admin_hdr,
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["repaired_count"] == 1


# ---------------------------------------------------------------------------
# 6. Special Judge (Multiple Valid Outputs) & Floating-Point Tolerance Checker
# ---------------------------------------------------------------------------
def test_special_checker_and_float_tolerance_checker(client_and_users):
    client, admin, admin_hdr, _, _ = client_and_users
    # Problem with multiple valid outputs (any pair (x, y) with x + y == N)
    ref_any_pair = "import sys\nn = int(sys.stdin.read().strip())\nprint(1, n - 1)"
    special_checker = """
def check(input_data, expected_output, actual_output):
    n = int(input_data.strip())
    a, b = map(int, actual_output.strip().split())
    return (a + b == n), f"{a}+{b} vs {n}"
"""
    db = SessionLocal()
    try:
        p_spec = Problem(
            code="SPEC_CHK",
            title="Any Pair Sum",
            reference_solution_code=ref_any_pair,
            checker_type="special",
            checker_code=special_checker,
        )
        p_spec.test_cases = [
            # Stored expected output is "4 6", reference outputs "1 9" -> BOTH valid via special checker!
            TestCase(input_data="10", expected_output="4 6", is_sample=True, order_index=0),
        ]
        p_flt = Problem(
            code="FLT_CHK",
            title="Float Tolerance",
            reference_solution_code="print('3.1415926')",
            checker_type="float",
            checker_tolerance=1e-4,
        )
        p_flt.test_cases = [
            TestCase(input_data="1", expected_output="3.14159", is_sample=True, order_index=0),
        ]
        db.add_all([p_spec, p_flt])
        db.commit()
        pid_spec, pid_flt = p_spec.id, p_flt.id
    finally:
        db.close()

    with (
        patch("app.test_integrity_service.call_judge_http", side_effect=_fake_judge_http),
        patch("app.test_integrity_service.has_active_judge_configured", return_value=True),
    ):
        db = SessionLocal()
        try:
            s_spec = validate_problem_tests(db, pid_spec)
            assert s_spec["status"] == "VERIFIED"
            assert s_spec["invalid_tests"] == 0

            s_flt = validate_problem_tests(db, pid_flt)
            assert s_flt["status"] == "VERIFIED"
            assert s_flt["invalid_tests"] == 0
        finally:
            db.close()


# ---------------------------------------------------------------------------
# 7. Admin Permissions, Secret Non-Exposure & Disabled Global Toggle
# ---------------------------------------------------------------------------
def test_admin_permissions_secret_isolation_and_global_toggle(client_and_users):
    client, admin, admin_hdr, student, student_hdr = client_and_users

    # Unauthenticated & student rejected on all integrity admin endpoints
    for ep in ("/api/admin/test-integrity/overview", "/api/admin/test-integrity/settings"):
        assert client.get(ep).status_code in (401, 403)
        assert client.get(ep, headers=student_hdr).status_code == 403
    assert client.put(
        "/api/admin/test-integrity/settings",
        json={"auto_test_validation": True},
        headers=student_hdr,
    ).status_code == 403

    # Create a problem while toggle is DISABLED -> should NOT enqueue automatic validation job
    r_create = client.post(
        "/api/problems",
        json={
            "code": "TOGGLE_OFF",
            "title": "Toggle Off Test",
            "statement_md": "Demo",
            "test_cases": [{"input_data": "1", "expected_output": "1", "is_sample": True, "order_index": 0}],
        },
        headers=admin_hdr,
    )
    assert r_create.status_code == 201
    pid = r_create.json()["id"]

    # Non-admin GET /api/problems/{pid} must NEVER expose reference_solution_code or hidden tests
    r_pub = client.get(f"/api/problems/{pid}", headers=student_hdr)
    assert r_pub.status_code == 200
    pub_json = r_pub.json()
    assert "reference_solution_code" not in pub_json
    assert "brute_solution_code" not in pub_json
    assert "validator_code" not in pub_json

    db = SessionLocal()
    try:
        jobs_off = db.query(TestValidationJob).filter(TestValidationJob.problem_id == pid).all()
        assert len(jobs_off) == 0
    finally:
        db.close()

    # Now ENABLE global Automatic Test Validation toggle -> adding a test automatically queues a job!
    r_on = client.put(
        "/api/admin/test-integrity/settings",
        json={"auto_test_validation": True},
        headers=admin_hdr,
    )
    assert r_on.status_code == 200
    assert r_on.json()["auto_test_validation"] is True

    r_add = client.post(
        f"/api/problems/{pid}/tests",
        json={"input_data": "2", "expected_output": "2", "is_sample": False, "order_index": 1},
        headers=admin_hdr,
    )
    assert r_add.status_code == 201

    db = SessionLocal()
    try:
        jobs_on = db.query(TestValidationJob).filter(TestValidationJob.problem_id == pid).all()
        assert len(jobs_on) >= 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 8. Fixed Test Generation Pipeline (Rejects Bad Inputs, Computes via Sandbox, Never Trusts AI Outputs)
# ---------------------------------------------------------------------------
def test_generation_pipeline_verifies_via_sandbox_and_rejects_bad_inputs():
    bundle = {
        "constraints_json": json.dumps({"array_first_token_is_count": True, "first_int_min": 1, "value_min": 1}),
        "validator_py": PAL_VALIDATOR_CODE,
        "solution_py": PAL_REF_CODE,
        "brute_py": PAL_BRUTE_CODE,
        "inputs": [
            {
                "input_data": "7\n11 23 121 456 9889 10 77",
                "sample_hint_output": "4 9889",
                "is_sample": True,
                "note": "sample",
            },
            {
                # Even if AI hallucinated wrong output, pipeline ignores AI output and computes 8 78987!
                "input_data": "8\n12321 45654 78987 101 111 222 333 4444",
                "sample_hint_output": "",
                "is_sample": False,
                "note": "pal37",
            },
            {
                # Invalid input violating element count -> must be REJECTED
                "input_data": "5\n11 22",
                "sample_hint_output": "",
                "is_sample": False,
                "note": "invalid",
            },
        ],
    }

    with (
        patch("app.test_integrity_service.call_judge_http", side_effect=_fake_judge_http),
        patch("app.test_integrity_service.has_active_judge_configured", return_value=True),
    ):
        res = verify_and_build_generated_tests(bundle, count=10)
        assert res["verification_status"] == "VERIFIED"
        assert res["requires_admin_review"] is False
        assert res["brute_verified"] is True
        assert res["rejected_count"] == 1
        assert res["count"] == 2
        assert res["tests"][1]["expected_output"] == "8 78987"
        assert res["tests"][1]["integrity_status"] == "VERIFIED"

    # When judge is offline -> tests must be UNVERIFIED + require admin review + never fabricated
    with patch("app.test_integrity_service.has_active_judge_configured", return_value=False):
        res_off = verify_and_build_generated_tests(bundle, count=10)
        assert res_off["verification_status"] == "UNVERIFIED"
        assert res_off["requires_admin_review"] is True
        assert res_off["tests"][1]["expected_output"] == ""
        assert res_off["tests"][1]["integrity_status"] == "UNVERIFIED"
