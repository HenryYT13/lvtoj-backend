"""Regression tests for:
1. AI provider priority (Groq first default, DeepSeek fallback, configurable in Admin Settings,
   translation caching, bounded timeouts, admin-only diagnostics without key leaks).
2. Markdown/LaTeX math repair (nested $, raw \\times, Unicode scripts, code-block preservation,
   English Problem N heading normalization).
3. Live judge status synchronization (/api/judge/mode, /api/status) and hiding internal
   infrastructure addresses from ordinary users.
4. VPS judge compatibility metadata (256 MB cap & GCC 14.2 C++26 compiler notes).
"""

import json
import urllib.error
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import ai_provider, config, judge_pool
from app.auth import create_access_token, hash_password
from app.database import Base, get_db
from app.main import app
from app.math_utils import normalize_math_markdown
from app.models import Problem, TestCase, User


class _FakeResp:
    def __init__(self, payload: dict, status: int = 200):
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture()
def env(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr("app.main.SessionLocal", TestingSessionLocal)
    monkeypatch.setattr("app.database.SessionLocal", TestingSessionLocal)
    ai_provider.reset_diagnostics_and_cache()

    db = TestingSessionLocal()
    admin = User(
        username="reg_admin",
        password_hash=hash_password("adminpass"),
        role="admin",
        is_approved=True,
        is_banned=False,
        active_session_token="reg-admin-jti",
    )
    student = User(
        username="reg_student",
        password_hash=hash_password("studentpass"),
        role="student",
        is_approved=True,
        is_banned=False,
        active_session_token="reg-student-jti",
    )
    db.add_all([admin, student])
    db.commit()
    db.refresh(admin)
    db.refresh(student)

    p = Problem(
        code="MATH_FIX",
        title="Khảo sát",
        title_en="Survey",
        statement_md="- Dòng 1: $N$ ($1 \\le N \\le $2 \\times 10$^5$).\n- $4937775 = $3 \\times 5$ \\times 5 \\times 65837$.\n```cpp\n// $keep \\times raw$\n```",
        statement_md_en="### Bài 1: Survey\n\\nLine 1: $N$ ($1 \\le N \\le $2 \\times 10$^5$).",
        time_limit_ms=1000,
        memory_limit_mb=1024,
        is_public=True,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    db.add(TestCase(problem_id=p.id, input_data="1\n", expected_output="1\n", is_sample=True, order_index=0))
    db.commit()

    admin_headers = {"Authorization": f"Bearer {create_access_token(admin, jti='reg-admin-jti')}"}
    student_headers = {"Authorization": f"Bearer {create_access_token(student, jti='reg-student-jti')}"}
    pid = p.id
    db.close()

    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_secret_groq_key_1234567890")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test_secret_deepseek_key_1234567890")
    monkeypatch.setattr(config, "GROQ_API_KEY", "gsk_test_secret_groq_key_1234567890")
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "sk-test_secret_deepseek_key_1234567890")
    monkeypatch.setattr(
        config,
        "JUDGE_NODES",
        json.dumps([{"name": "HP ProBook", "url": "http://100.85.68.96:9000", "token": "tok"}]),
    )
    monkeypatch.setattr(config, "JUDGE_SERVER_URL", "http://100.85.68.96:9000")
    monkeypatch.setattr(config, "VPS_JUDGE_URL", "http://127.0.0.1:9001")
    monkeypatch.setattr(config, "VPS_JUDGE_TOKEN", "vps-tok")

    client = TestClient(app)
    try:
        yield {
            "client": client,
            "SessionLocal": TestingSessionLocal,
            "admin_headers": admin_headers,
            "student_headers": student_headers,
            "pid": pid,
        }
    finally:
        app.dependency_overrides.clear()
        ai_provider.reset_diagnostics_and_cache()
        Base.metadata.drop_all(bind=engine)


def test_ai_settings_permissions_default_priority_and_no_key_leak(env):
    client = env["client"]

    # Unauthenticated & student blocked
    assert client.get("/api/admin/ai-settings").status_code == 401
    assert client.put("/api/admin/ai-settings", json={"priority": "deepseek_first"}).status_code == 401
    assert client.get("/api/admin/ai-settings", headers=env["student_headers"]).status_code == 403
    assert client.put("/api/admin/ai-settings", json={"priority": "deepseek_first"}, headers=env["student_headers"]).status_code == 403

    # Admin sees default groq_first and NO raw API keys
    r = client.get("/api/admin/ai-settings", headers=env["admin_headers"])
    assert r.status_code == 200
    body = r.json()
    assert body["priority"] == "groq_first"
    assert body["provider_order"] == ["groq", "deepseek"]
    assert body["providers"]["groq"]["configured"] is True
    assert body["providers"]["deepseek"]["configured"] is True
    raw_text = json.dumps(body)
    assert "gsk_test_secret" not in raw_text
    assert "sk-test_secret" not in raw_text

    # Admin updates priority -> persists
    r2 = client.put("/api/admin/ai-settings", json={"priority": "deepseek_first"}, headers=env["admin_headers"])
    assert r2.status_code == 200
    assert r2.json()["priority"] == "deepseek_first"
    assert r2.json()["provider_order"] == ["deepseek", "groq"]


def test_ai_translation_fallback_and_caching_and_math_preservation(env):
    SessionLocal = env["SessionLocal"]
    calls = []

    def fake_urlopen(req, timeout=15):
        calls.append(req.full_url)
        if "api.groq.com" in req.full_url:
            raise TimeoutError("groq timeout with gsk_test_secret_groq_key_1234567890")
        # DeepSeek fallback succeeds
        return _FakeResp({
            "content": [{
                "type": "text",
                "text": json.dumps({
                    "title_en": "Bài 1: Candy Sharing",
                    "statement_md_en": "### Bài 1: Candy Sharing\n\nGiven $1 \\le N \\le 2 \\times 10^{5}$.\n```cpp\nint x = 2 * 3;\n```",
                }),
            }]
        })

    db = SessionLocal()
    try:
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            t_en, s_en = ai_provider.translate_problem_with_fallback(
                "Chia kẹo",
                "Cho $1 \\le N \\le $2 \\times 10$^5$.\n```cpp\nint x = 2 * 3;\n```",
                db=db,
            )
        assert any("api.groq.com" in u for u in calls)
        assert any("/messages" in u for u in calls)
        assert t_en == "Problem 1: Candy Sharing"
        assert "### Problem 1: Candy Sharing" in s_en
        assert "$1 \\le N \\le 2 \\times 10^{5}$" in s_en
        assert "```cpp\nint x = 2 * 3;\n```" in s_en

        # Diagnostics record fallback and redact leaked key in error
        diag = ai_provider.get_ai_diagnostics(db)
        assert diag["cache"]["fallback_count"] >= 1
        assert "gsk_test_secret" not in json.dumps(diag)
        assert "gsk_<REDACTED>" in (diag["providers"]["groq"]["last_error"] or "")

        # Second identical call hits translation cache (0 HTTP calls)
        calls.clear()
        with patch("urllib.request.urlopen", side_effect=AssertionError("Should not call network on cache hit")):
            t_en2, s_en2 = ai_provider.translate_problem_with_fallback(
                "Chia kẹo",
                "Cho $1 \\le N \\le $2 \\times 10$^5$.\n```cpp\nint x = 2 * 3;\n```",
                db=db,
            )
        assert (t_en2, s_en2) == (t_en, s_en)
        assert ai_provider.get_ai_diagnostics(db)["cache"]["hits"] >= 1
    finally:
        db.close()


def test_math_normalizer_repairs_raw_times_and_preserves_code_blocks():
    # Nested $ around \times
    s1 = normalize_math_markdown("($1 \\le N \\le $2 \\times 10$^5$)", lang="vi")
    assert s1 == "($1 \\le N \\le 2 \\times 10^{5}$)"

    # Prime factorization nested $
    s2 = normalize_math_markdown("$4937775 = $3 \\times 5$ \\times 5 \\times 65837$", lang="vi")
    assert s2 == "$4937775 = 3 \\times 5 \\times 5 \\times 65837$"

    # Broken trailing \times + Unicode superscript
    s3 = normalize_math_markdown("($1 \\le n \\le 2$ \\times 10⁵)", lang="vi")
    assert s3 == "($1 \\le n \\le 2 \\times 10^{5}$)"

    # Nested $($i, j$)$
    s4 = normalize_math_markdown("Ô $($i, j$)$ là đỉnh.", lang="vi")
    assert s4 == "Ô $(i, j)$ là đỉnh."

    # Raw unwrapped 7 \times 3
    s5 = normalize_math_markdown("Ba thùng 7 kg: 7 \\times 3, tổng cộng.", lang="vi")
    assert "$7 \\times 3$" in s5

    # Preserves code blocks & inline code untouched + does not corrupt \neq
    src = "Cho $a \\neq b$.\n```cpp\n// $1 \\le $2 \\times 3$\n```\nDùng `2 \\times 3`."
    s6 = normalize_math_markdown(src, lang="vi")
    assert "```cpp\n// $1 \\le $2 \\times 3$\n```" in s6
    assert "`2 \\times 3`" in s6
    assert "$a \\neq b$" in s6

    # English mode converts ### Bài 1: -> ### Problem 1: and cleans literal \n
    s7 = normalize_math_markdown("### Bài 1: Unlock\n\\nText here.", lang="en")
    assert s7.startswith("### Problem 1: Unlock\n\nText here.")


def test_problem_api_returns_repaired_math_and_english_heading(env):
    client = env["client"]
    r = client.get(f"/api/problems/{env['pid']}")
    assert r.status_code == 200
    data = r.json()
    assert "($1 \\le N \\le 2 \\times 10^{5}$)" in data["statement_md"]
    assert "$4937775 = 3 \\times 5 \\times 5 \\times 65837$" in data["statement_md"]
    assert "```cpp\n// $keep \\times raw$\n```" in data["statement_md"]
    assert data["statement_md_en"].startswith("### Problem 1: Survey")
    assert "($1 \\le N \\le 2 \\times 10^{5}$)" in data["statement_md_en"]


def test_judge_status_sync_and_no_internal_ip_leak(env):
    client = env["client"]

    # 1. Home judge offline -> /api/judge/mode reports offline, NO internal IP leaked
    with patch("urllib.request.urlopen", side_effect=ConnectionError("Connection refused to 100.85.68.96:9000")):
        jm = client.get("/api/judge/mode")
        assert jm.status_code == 200
        jdata = jm.json()
        assert jdata["active_mode"] == "home"
        assert jdata["active_judge_status"] == "offline"
        assert "100.85.68.96" not in json.dumps(jdata)
        assert "127.0.0.1" not in json.dumps(jdata)

        st = client.get("/api/status")
        assert st.status_code == 200
        assert "100.85.68.96" not in json.dumps(st.json())
        assert "127.0.0.1" not in json.dumps(st.json())

        # User submission error hides internal IP and provides structured code
        sub = client.post(
            "/api/submissions/judge",
            json={"problem_id": env["pid"], "language": "python3", "source_code": "print(1)"},
            headers=env["student_headers"],
        )
        assert sub.status_code == 502
        assert sub.json()["detail"]["code"] == "JUDGE_OFFLINE"
        assert "100.85.68.96" not in json.dumps(sub.json())

    # 2. Switch to VPS Judging Mode -> /api/judge/mode immediately reflects VPS online + 256 MB cap
    def vps_ok_urlopen(req, timeout=10):
        if "127.0.0.1:9001" in req.full_url:
            return _FakeResp({
                "status": "ok",
                "sandbox_ready": True,
                "sandbox": "bubblewrap+cgroupv2",
                "active_jobs": 0,
                "queued_jobs": 0,
                "max_concurrent_jobs": 1,
                "max_queue_size": 20,
                "limits": {"max_run_memory_mb": 256, "cpu_quota_pct": 70, "network": "disabled"},
                "compiler_notes": {"gxx_family": "GCC 14.2 (Debian Trixie)", "cpp26_experimental": True},
            })
        raise ConnectionError("home offline")

    with patch("urllib.request.urlopen", side_effect=vps_ok_urlopen):
        t_on = client.put(
            "/api/admin/judge-settings",
            json={"vps_judging_mode": True},
            headers=env["admin_headers"],
        )
        assert t_on.status_code == 200

        jm2 = client.get("/api/judge/mode")
        assert jm2.status_code == 200
        d2 = jm2.json()
        assert d2["active_mode"] == "vps"
        assert d2["active_judge_status"] == "online"
        assert d2["vps_limits"]["max_run_memory_mb"] == 256
        assert d2["vps_compiler_notes"]["cpp26_experimental"] is True
        assert "127.0.0.1" not in json.dumps(d2)
