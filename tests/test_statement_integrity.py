r"""Comprehensive regression and integration tests for the Automatic Markdown & LaTeX Integrity System.

Covers all 18 required test scenarios:
1. Inline and display math ($...$, $$...$$, multi-line $$).
2. Nested braces (\frac{a^{2} + b_{i,j}}{\sqrt{x+1}}).
3. Fractions, exponents, subscripts, matrices (pmatrix/bmatrix), and cases environments.
4. Inequality symbols (\le, \ge, \neq, \ne, \notin).
5. Vietnamese Unicode preservation.
6. Markdown tables containing LaTeX (including unescaped | in $|A_i + B_j|$).
7. Code blocks (fenced & inline) containing dollar signs and backslashes.
8. JSON escaping, double escaping (\\le, \\times), literal \\n, and ASCII control-char corruptions.
9. Malformed Markdown (unclosed code fences, missing heading spaces, broken multi-line tables).
10. Unsupported & forbidden LaTeX commands.
11. Idempotent normalization (norm(norm(x)) == norm(x)) and clean statements untouched.
12. Rendering error fallback telemetry & background queueing.
13. XSS protection (<script>, javascript:, onerror=).
14. Concurrent admin edits optimistic lock (source_content_hash).
15. Backend restart & job recovery without Docker Judge online.
16. Rollback of applied statement repairs.
17. Disabled vs enabled global `auto_statement_validation` toggle & admin permissions.
18. Official contest staging, presentation-only repairs NOT triggering test rejudging,
    and PocketBase startup non-empty DB wipe guard.
"""

from datetime import datetime, timedelta
import os
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-bytes-long")
os.environ["DISABLE_TEST_INTEGRITY_WORKER"] = "1"

from app.auth import create_access_token, hash_password
from app.database import SessionLocal
from app.main import app
from app.models import (
    Contest,
    ContestProblem,
    Problem,
    StatementIntegrityFinding,
    StatementRepairRevision,
    StatementValidationJob,
    TestValidationJob,
    User,
)
from app.pb_sync import sync_from_pocketbase
from app.statement_integrity_service import (
    analyze_statement_content,
    apply_statement_repairs,
    classify_statement_change,
    enqueue_statement_validation_job,
    is_auto_statement_validation_enabled,
    normalize_statement_deterministic,
    process_single_statement_job,
    recover_interrupted_statement_jobs,
    rollback_statement_repair,
    set_auto_statement_validation_enabled,
    validate_problem_statements,
    validate_statement_ast,
)
from app.test_integrity_worker import run_worker_tick


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        clean = SessionLocal()
        try:
            set_auto_statement_validation_enabled(clean, False)
            clean.query(StatementValidationJob).filter(
                StatementValidationJob.status.in_(["pending", "running", "retry_wait"])
            ).delete(synchronize_session=False)
            clean.commit()
        finally:
            clean.close()


def _make_user(db, username: str, role: str = "student") -> tuple[User, dict]:
    import uuid

    jti = uuid.uuid4().hex
    u = db.query(User).filter(User.username == username).first()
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
        u.role = role
        u.is_approved = True
        u.active_session_token = jti
    db.commit()
    db.refresh(u)
    token = create_access_token(u, jti=jti)
    return u, {"Authorization": f"Bearer {token}"}


def _make_problem(db, code: str, statement_md: str, *, statement_md_en: str = None, editorial_md: str = None) -> Problem:
    existing = db.query(Problem).filter(Problem.code == code).first()
    if existing:
        db.delete(existing)
        db.commit()
    p = Problem(
        code=code,
        title=f"Problem {code}",
        statement_md=statement_md,
        statement_md_en=statement_md_en,
        editorial_md=editorial_md,
        is_public=True,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


# ---------------------------------------------------------------------------
# 1-11. Deterministic AST Validator & Idempotent Normalizer Unit Tests
# ---------------------------------------------------------------------------
def test_clean_complex_math_and_vietnamese_unicode_untouched():
    """Verify inline/display math, nested braces, fractions, matrices, cases,
    inequalities, and Vietnamese Unicode remain VERIFIED and completely unchanged."""
    clean_md = (
        "### Bài 1: Ma trận và hàm phân mảnh\n\n"
        "Cho số nguyên dương $n$ ($1 \\le n \\le 10^{5}$) và tập $S$ với $x \\notin S$, $a \\neq b$.\n\n"
        "Xét phân số có ngoặc lồng nhau: $\\frac{a^{2} + b_{i,j}}{\\sqrt{x + 1}} \\ge 0$.\n\n"
        "$$\n"
        "f(x) = \\begin{cases}\n"
        "  x^{2} + 1 & \\text{nếu } x \\ge 0 \\\\\n"
        "  -x & \\text{nếu } x < 0\n"
        "\\end{cases}\n"
        "$$\n\n"
        "$$\n"
        "M = \\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}, \\quad "
        "B = \\begin{bmatrix} a_{1,1} & a_{1,2} \\\\ a_{2,1} & a_{2,2} \\end{bmatrix}\n"
        "$$\n"
    )
    res = analyze_statement_content(clean_md, lang="vi")
    assert res["status"] == "VERIFIED", f"Clean statement flagged: {res['issues_before']}"
    assert res["changed"] is False
    assert res["proposed_content"] == clean_md
    assert res["idempotent"] is True


def test_code_blocks_with_dollars_and_backslashes_preserved_verbatim():
    """Code fences and inline code spans containing $, \\times, \\n, and #include must never be altered."""
    md = (
        "### Bài 2: Shell và C++\n\n"
        "Chạy lệnh `echo $HOME \\times \\n` trong terminal.\n\n"
        "```cpp\n"
        "#include <bits/stdc++.h>\n"
        "int main() {\n"
        "    printf(\"$1 \\\\le n \\\\le 10^5\\n\");\n"
        "}\n"
        "```\n"
    )
    res = analyze_statement_content(md, lang="vi")
    assert res["status"] == "VERIFIED"
    assert res["proposed_content"] == md
    assert normalize_statement_deterministic(md, lang="vi") == md


def test_markdown_table_with_latex_abs_pipes_repaired_and_idempotent():
    """Unescaped `|` inside `$|A_i + B_j|$` inside GFM tables (like #18 CAYTHONG, #55 MAN)
    must be safely converted to `\\vert ` without breaking columns or semantics."""
    md = (
        "#### Ví dụ\n\n"
        "| Input | Output | Giải thích |\n"
        "| --- | --- | --- |\n"
        "| 3<br>1 2 3 | 6 | Giá trị $|A_i + B_j|$ và $|2 - (-1)| + |1 - 4| = 6$. |\n"
    )
    res = analyze_statement_content(md, lang="vi")
    assert res["status"] == "REPAIRED"
    assert res["idempotent"] is True
    assert res["change_classification"] == "presentation_only"
    assert r"\vert" in res["proposed_content"]
    assert res["issues_after"] == []
    # Applying normalizer again must be strictly idempotent
    assert normalize_statement_deterministic(res["proposed_content"], lang="vi") == res["proposed_content"]


def test_multiple_inline_math_spans_never_merged_across_prose():
    """Regression test for #15 CAU3: separate `$k=4$` and `$\\ge 4$` spans must stay separate."""
    md = (
        "| 4 | Phương án 1 ($k=4$): Cây có lượng gỗ $\\ge 4$ là 10, 4, 5. "
        "Tổng = 19.<br>Phương án 2 ($k=5$): Cây có lượng gỗ $\\ge 5$ là 10, 5. |\n"
    )
    out = normalize_statement_deterministic(md, lang="vi")
    assert out == md
    val = validate_statement_ast(out, lang="vi")
    assert val["valid"] is True


def test_json_escaping_double_escaping_and_control_char_corruptions():
    """Covers real production corruptions from #8 KETNOI, #40 BUS, #55 MAN, and #45 MAUVAT."""
    corrupted = (
        "###Bài 1: Mạng kết nối\n"
        "Cho $1 \\\\le N \\\\le $2 \\times 10$^5$ và $0 \\le M \\le 2 \times 10^{5}$.\\n"
        "Với $u \neq v$, đi theo $1 \to 2 \to 4$.\n"
        "Khoảng cách $|$x_i - x_j$| + |$y_i - y_j$|$.\n"
    )
    res = analyze_statement_content(corrupted, lang="vi")
    assert res["status"] == "REPAIRED", f"Expected REPAIRED, got {res}"
    assert res["idempotent"] is True
    assert res["change_classification"] == "presentation_only"
    repaired = res["proposed_content"]
    assert "### Bài 1: Mạng kết nối" in repaired
    assert r"$1 \le N \le 2 \times 10^{5}$" in repaired
    assert r"$0 \le M \le 2 \times 10^{5}$" in repaired
    assert r"$u \neq v$" in repaired
    assert r"$1 \to 2 \to 4$" in repaired
    assert r"$|x_i - x_j| + |y_i - y_j|$" in repaired
    assert ".\\n" not in repaired
    assert "\t" not in repaired


def test_malformed_markdown_unclosed_fence_and_broken_multiline_table():
    """Unclosed fenced code block -> NEEDS_REVIEW (not auto-guessed); broken multi-line sample table -> REPAIRED."""
    unclosed = "### Bài 1\n```cpp\nint x = 1;\n"
    res_unclosed = analyze_statement_content(unclosed, lang="vi")
    assert res_unclosed["status"] in ("NEEDS_REVIEW", "INVALID")
    assert "unclosed_code_fence" in res_unclosed["error_categories"]

    broken_table = (
        "| `NGUYENTO.INP` | `NGUYENTO.OUT` |\n"
        "| :--- | :--- |\n"
        "| 5\n"
        "1 2 3 4 5 | 3 |\n"
    )
    res_tbl = analyze_statement_content(broken_table, lang="vi")
    assert res_tbl["status"] == "REPAIRED"
    assert "| 5<br>1 2 3 4 5 | 3 |" in res_tbl["proposed_content"]
    assert res_tbl["idempotent"] is True


def test_unsupported_latex_commands_and_unclosed_braces_flagged():
    """Unsupported/forbidden LaTeX commands and unclosed braces must be detected and require review."""
    bad_cmd = "Tính $\\nonexistentcmd{x}$ và $\\href{javascript:alert(1)}{click}$."
    res_cmd = analyze_statement_content(bad_cmd, lang="vi")
    assert res_cmd["status"] in ("NEEDS_REVIEW", "INVALID")
    assert "unsupported_latex_command" in res_cmd["error_categories"]

    bad_brace = "Giá trị $\\frac{a + b}{c$ bị thiếu ngoặc."
    res_brace = analyze_statement_content(bad_brace, lang="vi")
    assert res_brace["status"] in ("NEEDS_REVIEW", "INVALID")
    assert "unclosed_latex_brace" in res_brace["error_categories"]


def test_xss_html_and_javascript_urls_marked_invalid_and_never_auto_repaired():
    """Stored statements are untrusted data; XSS payloads must be marked INVALID."""
    xss1 = "Đề bài <script>alert(1)</script> với $n \\le 10$."
    r1 = analyze_statement_content(xss1, lang="vi")
    assert r1["status"] == "INVALID"
    assert r1["changed"] is False
    assert "xss_or_unsafe_html" in r1["error_categories"]

    xss2 = "Xem [tài liệu](javascript:alert(1)) hoặc <img src=x onerror=alert(1)>."
    r2 = analyze_statement_content(xss2, lang="vi")
    assert r2["status"] == "INVALID"
    assert "xss_or_unsafe_html" in r2["error_categories"]


# ---------------------------------------------------------------------------
# 12-18. API, Concurrency, Restart Recovery, Rollback, Toggle & Contest Tests
# ---------------------------------------------------------------------------
def test_concurrent_admin_edit_prevents_stale_repair_overwrite(db_session):
    """Optimistic concurrency lock (`source_content_hash`) must reject applying a stale repair
    after an admin concurrently edits the statement."""
    p = _make_problem(db_session, "STMT_CONC", "Cho ($1 \\le N \\le $2 \\times 10$^5$).")
    validate_problem_statements(db_session, p.id, auto_repair=False)

    # Admin edits the statement concurrently before the repair is applied
    p.statement_md = "Cho ($1 \\le N \\le 5 \\times 10^{5}$) — đã sửa thủ công bởi Admin."
    db_session.commit()

    res = apply_statement_repairs(db_session, p.id)
    assert res["applied_count"] == 0
    assert len(res["skipped_stale_findings"]) == 1
    db_session.refresh(p)
    assert "5 \\times 10^{5}" in p.statement_md


def test_backend_restart_recovery_and_worker_without_judge(db_session):
    """Interrupted `running` StatementValidationJob must recover on restart and complete
    purely locally WITHOUT requiring Docker/VPS Judge to be online."""
    p = _make_problem(db_session, "STMT_RESTART", "Cho ($1 \\le n \\le 2$ \\times 10⁵).")
    set_auto_statement_validation_enabled(db_session, True)

    job = StatementValidationJob(
        problem_id=p.id,
        trigger="manual",
        status="running",
        auto_repair=True,
        started_at=datetime.utcnow(),
    )
    db_session.add(job)
    db_session.commit()
    job_id = job.id

    recovered = recover_interrupted_statement_jobs(db_session)
    assert recovered >= 1
    db_session.refresh(job)
    assert job.status == "pending"

    # Run worker tick while proving judge_pool is never called
    with patch("app.judge_pool.call_judge_http", side_effect=AssertionError("Judge must NOT be called")):
        did_work = run_worker_tick(allow_periodic_enqueue=False)
    assert did_work is True

    db_session.refresh(job)
    db_session.refresh(p)
    assert job.status == "completed"
    assert r"$1 \le n \le 2 \times 10^{5}$" in p.statement_md
    assert p.statement_integrity_status in ("VERIFIED", "REPAIRED")
    set_auto_statement_validation_enabled(db_session, False)


def test_rollback_restores_previous_statement_version(client, db_session):
    """Applying a repair creates a reversible revision; rollback restores exact original content."""
    _, admin_headers = _make_user(db_session, "stmt_admin_rb", role="admin")
    orig = "Cho ($1 \\le N \\le $2 \\times 10$^5$)."
    p = _make_problem(db_session, "STMT_RB", orig)

    r_val = client.post(
        f"/api/admin/test-integrity/statements/problems/{p.id}/validate",
        json={"auto_repair": False, "force": True, "synchronous": True},
        headers=admin_headers,
    )
    assert r_val.status_code == 200

    r_apply = client.post(
        f"/api/admin/test-integrity/statements/problems/{p.id}/apply",
        json={},
        headers=admin_headers,
    )
    assert r_apply.status_code == 200
    assert r_apply.json()["applied_count"] == 1
    db_session.refresh(p)
    assert p.statement_md == "Cho ($1 \\le N \\le 2 \\times 10^{5}$)."

    r_rb = client.post(
        f"/api/admin/test-integrity/statements/problems/{p.id}/rollback",
        json={},
        headers=admin_headers,
    )
    assert r_rb.status_code == 200
    assert r_rb.json().get("rolled_back") is True or r_rb.json().get("revision_id") is not None
    db_session.refresh(p)
    assert p.statement_md == orig


def test_official_contest_staging_requires_explicit_approval(client, db_session):
    """Active/finalized official contest statements must be staged and require admin approval."""
    _, admin_headers = _make_user(db_session, "stmt_admin_ct", role="admin")
    p = _make_problem(db_session, "STMT_CONTEST", "Cho ($1 \\le N \\le $2 \\times 10$^5$).")
    now = datetime.utcnow()
    existing_c = db_session.query(Contest).filter(Contest.code == "CT_STMT_TEST").first()
    if existing_c:
        db_session.delete(existing_c)
        db_session.commit()
    contest = Contest(
        code="CT_STMT_TEST",
        title="Official Contest Statement Test",
        start_time=now - timedelta(hours=1),
        end_time=now + timedelta(hours=2),
        is_public=True,
    )
    db_session.add(contest)
    db_session.commit()
    db_session.refresh(contest)
    db_session.add(ContestProblem(contest_id=contest.id, problem_id=p.id, points=100.0, order_index=0))
    db_session.commit()

    # Even with auto_repair=True, active contest must stage without mutating!
    validate_problem_statements(db_session, p.id, auto_repair=True)
    db_session.refresh(p)
    assert "$2 \\times 10$^5$" in p.statement_md

    # Apply without approval -> 409 Conflict
    r_deny = client.post(
        f"/api/admin/test-integrity/statements/problems/{p.id}/apply",
        json={"approve_contest_changes": False},
        headers=admin_headers,
    )
    assert r_deny.status_code == 409

    # Apply with explicit approval -> 200 OK
    r_ok = client.post(
        f"/api/admin/test-integrity/statements/problems/{p.id}/apply",
        json={"approve_contest_changes": True},
        headers=admin_headers,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["applied_count"] == 1
    db_session.refresh(p)
    assert p.statement_md == "Cho ($1 \\le N \\le 2 \\times 10^{5}$)."


def test_disabled_toggle_and_admin_permissions_and_presentation_only_no_test_rejudge(client, db_session):
    """Verify:
    - Non-admin users get 403 on statement integrity endpoints.
    - Disabled global toggle does NOT enqueue background statement validation on edit.
    - Presentation-only statement edits do NOT enqueue TestValidationJob.
    """
    _, user_headers = _make_user(db_session, "stmt_norm_user", role="user")
    _, admin_headers = _make_user(db_session, "stmt_admin_perm", role="admin")

    assert client.get("/api/admin/test-integrity/statements/overview", headers=user_headers).status_code == 403
    assert client.put(
        "/api/admin/test-integrity/statements/settings",
        json={"auto_statement_validation": True},
        headers=user_headers,
    ).status_code == 403

    # Ensure toggle is disabled
    r_off = client.put(
        "/api/admin/test-integrity/statements/settings",
        json={"auto_statement_validation": False},
        headers=admin_headers,
    )
    assert r_off.status_code == 200
    assert is_auto_statement_validation_enabled(db_session) is False

    p = _make_problem(db_session, "STMT_NO_REJUDGE", "Cho $1 \\le n \\le 10^5$.")
    # Update with presentation-only formatting tweak (10^5 -> 10^{5})
    assert classify_statement_change("Cho $1 \\le n \\le 10^5$.", "Cho $1 \\le n \\le 10^{5}$.") == "presentation_only"
    assert classify_statement_change("Cho $1 \\le n \\le 10^5$.", "Cho $1 \\le n \\le 10^{6}$.") == "semantic_risk"

    before_stmt_jobs = db_session.query(StatementValidationJob).filter(StatementValidationJob.problem_id == p.id).count()
    before_test_jobs = db_session.query(TestValidationJob).filter(TestValidationJob.problem_id == p.id).count()

    r_upd = client.put(
        f"/api/problems/{p.id}",
        json={"statement_md": "Cho $1 \\le n \\le 10^{5}$."},
        headers=admin_headers,
    )
    assert r_upd.status_code == 200
    after_stmt_jobs = db_session.query(StatementValidationJob).filter(StatementValidationJob.problem_id == p.id).count()
    after_test_jobs = db_session.query(TestValidationJob).filter(TestValidationJob.problem_id == p.id).count()
    assert after_stmt_jobs == before_stmt_jobs
    assert after_test_jobs == before_test_jobs


def test_render_error_telemetry_endpoint(client, db_session):
    """Client rendering fallback telemetry logs errors cleanly and stays non-destructive."""
    p = _make_problem(db_session, "STMT_TELEM", "Cho $\\broken{1}$.")
    r = client.post(
        f"/api/problems/{p.id}/render-error",
        json={"field": "statement_md", "expression": "\\broken{1}", "error": "Undefined control sequence"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["queued"] is True or data.get("throttled") is True


def test_pb_sync_never_wipes_nonempty_local_sqlite(db_session):
    """Regression guard: PocketBase startup sync must NEVER delete existing local SQLite problems."""
    p = _make_problem(db_session, "PB_SAFE_GUARD", "Keep me safe $n \\le 10$.")
    with patch("app.pb_sync.PocketBaseClient") as mock_cls:
        mock_cls.return_value.enabled = True
        sync_from_pocketbase(SessionLocal)
    assert db_session.get(Problem, p.id) is not None
