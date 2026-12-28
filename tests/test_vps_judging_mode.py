"""Tests for temporary VPS Judging Mode fallback: routing, permissions, persistence,
unavailability handling, non-interruption of in-flight jobs, and VPS worker queue/sandbox guards."""

import importlib.util
import json
import os
import sys
import threading
import time
import urllib.error
from io import BytesIO
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import config, judge_pool
from app.auth import create_access_token, hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Problem, Submission, SystemSetting, TestCase, User


# Load vps_judge_server module directly for unit-testing queue + sandbox guards
_VPS_WORKER_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "vps-judge", "vps_judge_server.py")
)
_VPS_SPEC = importlib.util.spec_from_file_location("vps_judge_server", _VPS_WORKER_PATH)
vps_judge_server = importlib.util.module_from_spec(_VPS_SPEC)
assert _VPS_SPEC and _VPS_SPEC.loader
sys.modules["vps_judge_server"] = vps_judge_server
_VPS_SPEC.loader.exec_module(vps_judge_server)


class _FakeHTTPResponse:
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
def test_env(monkeypatch):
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

    db = TestingSessionLocal()
    admin = User(
        username="vps_admin",
        password_hash=hash_password("adminpass"),
        role="admin",
        is_approved=True,
        is_banned=False,
        active_session_token="admin-jti",
    )
    student = User(
        username="vps_student",
        password_hash=hash_password("studentpass"),
        role="student",
        is_approved=True,
        is_banned=False,
        active_session_token="student-jti",
    )
    db.add_all([admin, student])
    db.commit()
    db.refresh(admin)
    db.refresh(student)

    p1 = Problem(
        code="VPS_A",
        title="Problem A",
        statement_md="Add two numbers",
        time_limit_ms=1000,
        memory_limit_mb=256,
        is_public=True,
    )
    p2 = Problem(
        code="VPS_B",
        title="Problem B",
        statement_md="Multiply two numbers",
        time_limit_ms=1000,
        memory_limit_mb=256,
        is_public=True,
    )
    db.add_all([p1, p2])
    db.commit()
    db.refresh(p1)
    db.refresh(p2)

    db.add_all([
        TestCase(problem_id=p1.id, input_data="2 3\n", expected_output="5\n", is_sample=True, order_index=0),
        TestCase(problem_id=p2.id, input_data="4 5\n", expected_output="20\n", is_sample=True, order_index=0),
    ])
    db.commit()

    admin_headers = {"Authorization": f"Bearer {create_access_token(admin, jti='admin-jti')}"}
    student_headers = {"Authorization": f"Bearer {create_access_token(student, jti='student-jti')}"}
    p1_id = p1.id
    p2_id = p2.id
    db.close()

    monkeypatch.setattr(
        config,
        "JUDGE_NODES",
        json.dumps([{"name": "HP ProBook", "url": "http://home-judge:9000", "token": "home-tok"}]),
    )
    monkeypatch.setattr(config, "JUDGE_SERVER_URL", "http://home-judge:9000")
    monkeypatch.setattr(config, "JUDGE_API_TOKEN", "home-tok")
    monkeypatch.setattr(config, "VPS_JUDGE_URL", "http://127.0.0.1:9001")
    monkeypatch.setattr(config, "VPS_JUDGE_TOKEN", "vps-secret-tok")
    judge_pool._rr_index = 0
    judge_pool._unhealthy_until.clear()

    client = TestClient(app)
    try:
        yield {
            "client": client,
            "SessionLocal": TestingSessionLocal,
            "admin_headers": admin_headers,
            "student_headers": student_headers,
            "p1_id": p1_id,
            "p2_id": p2_id,
        }
    finally:
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=engine)


def test_admin_permissions_enforced_for_judge_settings(test_env):
    client = test_env["client"]

    # Unauthenticated
    assert client.get("/api/admin/judge-settings").status_code == 401
    assert client.put("/api/admin/judge-settings", json={"vps_judging_mode": True}).status_code == 401

    # Non-admin student
    assert client.get("/api/admin/judge-settings", headers=test_env["student_headers"]).status_code == 403
    assert client.put(
        "/api/admin/judge-settings",
        json={"vps_judging_mode": True},
        headers=test_env["student_headers"],
    ).status_code == 403

    # Admin succeeds
    with patch("urllib.request.urlopen", side_effect=ConnectionError("offline")):
        r_get = client.get("/api/admin/judge-settings", headers=test_env["admin_headers"])
        assert r_get.status_code == 200
        assert r_get.json()["vps_judging_mode"] is False
        assert r_get.json()["active_mode"] == "home"

        r_put = client.put(
            "/api/admin/judge-settings",
            json={"vps_judging_mode": True},
            headers=test_env["admin_headers"],
        )
        assert r_put.status_code == 200
        assert r_put.json()["vps_judging_mode"] is True
        assert r_put.json()["active_mode"] == "vps"
        assert r_put.json()["updated_by"] == "vps_admin"


def test_vps_judging_mode_persists_in_database_across_sessions(test_env):
    client = test_env["client"]
    SessionLocal = test_env["SessionLocal"]

    with patch("urllib.request.urlopen", side_effect=ConnectionError("offline")):
        resp = client.put(
            "/api/admin/judge-settings",
            json={"vps_judging_mode": True},
            headers=test_env["admin_headers"],
        )
        assert resp.status_code == 200

    # Verify directly from a brand-new DB session
    db = SessionLocal()
    try:
        row = db.get(SystemSetting, judge_pool.VPS_JUDGING_MODE_KEY)
        assert row is not None
        assert row.value == "true"
        assert judge_pool.is_vps_judging_mode(db) is True
    finally:
        db.close()

    # Disable again and verify persistence
    with patch("urllib.request.urlopen", side_effect=ConnectionError("offline")):
        resp2 = client.put(
            "/api/admin/judge-settings",
            json={"vps_judging_mode": False},
            headers=test_env["admin_headers"],
        )
        assert resp2.status_code == 200

    db2 = SessionLocal()
    try:
        row2 = db2.get(SystemSetting, judge_pool.VPS_JUDGING_MODE_KEY)
        assert row2 is not None
        assert row2.value == "false"
        assert judge_pool.is_vps_judging_mode(db2) is False
    finally:
        db2.close()


def test_routing_switches_globally_between_home_and_vps_judge(test_env):
    client = test_env["client"]
    called = []

    def fake_urlopen(req, timeout=60):
        called.append((req.full_url, req.get_header("X-judge-token")))
        if req.full_url.endswith("/health"):
            return _FakeHTTPResponse({
                "status": "ok",
                "sandbox_ready": True,
                "sandbox": "bubblewrap+cgroupv2",
                "active_jobs": 0,
                "queued_jobs": 0,
                "max_concurrent_jobs": 1,
                "max_queue_size": 20,
            })
        return _FakeHTTPResponse({
            "verdict": "AC",
            "execution_time_ms": 15,
            "passed_tests": 1,
            "total_tests": 1,
            "compile_output": "",
            "test_results": [{"index": 1, "verdict": "AC", "time_ms": 15, "output": "5\n", "stderr": ""}],
        })

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        # 1. Default (disabled) -> routes to Home Docker Judge
        r1 = client.post(
            "/api/submissions/judge",
            json={"problem_id": test_env["p1_id"], "language": "cpp26_themis", "source_code": "int main(){}"},
            headers=test_env["student_headers"],
        )
        assert r1.status_code == 201, r1.text
        assert r1.json()["verdict"] == "AC"
        assert r1.json()["verdict_source"] == "server"
        assert called[-1] == ("http://home-judge:9000/judge", "home-tok")

        # 2. Enable VPS Judging Mode
        t_on = client.put(
            "/api/admin/judge-settings",
            json={"vps_judging_mode": True},
            headers=test_env["admin_headers"],
        )
        assert t_on.status_code == 200
        assert t_on.json()["active_mode"] == "vps"
        assert t_on.json()["vps_judge"]["available"] is True

        # Submissions across BOTH Problem 1 and Problem 2 + sample run route to VPS Judge
        called.clear()
        for pid in (test_env["p1_id"], test_env["p2_id"]):
            r = client.post(
                "/api/submissions/judge",
                json={"problem_id": pid, "language": "python3", "source_code": "print(5)"},
                headers=test_env["student_headers"],
            )
            assert r.status_code == 201, r.text
            assert called[-1] == ("http://127.0.0.1:9001/judge", "vps-secret-tok")

        rs = client.post(
            "/api/submissions/sample",
            json={"problem_id": test_env["p1_id"], "language": "cpp17", "source_code": "int main(){}"},
            headers=test_env["student_headers"],
        )
        assert rs.status_code == 200, rs.text
        assert called[-1] == ("http://127.0.0.1:9001/judge", "vps-secret-tok")

        # 3. Disable VPS Judging Mode -> restores Home Docker Judge routing
        t_off = client.put(
            "/api/admin/judge-settings",
            json={"vps_judging_mode": False},
            headers=test_env["admin_headers"],
        )
        assert t_off.status_code == 200
        assert t_off.json()["active_mode"] == "home"

        called.clear()
        r_restored = client.post(
            "/api/submissions/judge",
            json={"problem_id": test_env["p2_id"], "language": "cpp20", "source_code": "int main(){}"},
            headers=test_env["student_headers"],
        )
        assert r_restored.status_code == 201, r_restored.text
        assert called[-1] == ("http://home-judge:9000/judge", "home-tok")


def test_vps_judge_unavailability_and_status_reporting(test_env, monkeypatch):
    client = test_env["client"]

    # Enable VPS Judging Mode
    with patch("urllib.request.urlopen", side_effect=ConnectionError("offline")):
        assert client.put(
            "/api/admin/judge-settings",
            json={"vps_judging_mode": True},
            headers=test_env["admin_headers"],
        ).status_code == 200

        # 1. VPS Judge offline -> returns 503 VPS_JUDGE_UNAVAILABLE (never silently hits home judge)
        r_down = client.post(
            "/api/submissions/judge",
            json={"problem_id": test_env["p1_id"], "language": "python3", "source_code": "print(5)"},
            headers=test_env["student_headers"],
        )
        assert r_down.status_code == 503
        assert r_down.json()["detail"]["code"] == "VPS_JUDGE_UNAVAILABLE"

        # Status endpoint reports active_judging_mode == "vps" and vps_judge.available == False
        st = client.get("/api/status")
        assert st.status_code == 200
        st_data = st.json()
        assert st_data["active_judging_mode"] == "vps"
        assert st_data["vps_judging_mode"] is True
        assert st_data["vps_judge"]["available"] is False

    # 2. VPS Judge returns 503 (e.g. queue full) -> propagated as 503
    http_503 = urllib.error.HTTPError(
        url="http://127.0.0.1:9001/judge",
        code=503,
        msg="Service Unavailable",
        hdrs={},
        fp=BytesIO(json.dumps({"detail": {"code": "VPS_JUDGE_QUEUE_FULL", "message": "Queue full"}}).encode("utf-8")),
    )
    with patch("urllib.request.urlopen", side_effect=http_503):
        r_busy = client.post(
            "/api/submissions/judge",
            json={"problem_id": test_env["p1_id"], "language": "python3", "source_code": "print(5)"},
            headers=test_env["student_headers"],
        )
        assert r_busy.status_code == 503
        assert "Queue full" in r_busy.json()["detail"]["message"]

    # 3. VPS_JUDGE_URL unconfigured while VPS mode enabled -> 503 VPS_JUDGE_NOT_CONFIGURED
    monkeypatch.setattr(config, "VPS_JUDGE_URL", "")
    r_unconf = client.post(
        "/api/submissions/judge",
        json={"problem_id": test_env["p1_id"], "language": "python3", "source_code": "print(5)"},
        headers=test_env["student_headers"],
    )
    assert r_unconf.status_code == 503
    assert r_unconf.json()["detail"]["code"] == "VPS_JUDGE_NOT_CONFIGURED"


def test_toggling_mode_does_not_interrupt_in_flight_submission(test_env):
    client = test_env["client"]
    SessionLocal = test_env["SessionLocal"]

    # Enable VPS mode in DB
    db = SessionLocal()
    judge_pool.set_vps_judging_mode(db, True)
    db.close()

    started = threading.Event()
    allow_finish = threading.Event()
    called_urls = []

    def slow_urlopen(req, timeout=60):
        called_urls.append(req.full_url)
        if req.full_url.endswith("/health"):
            return _FakeHTTPResponse({"status": "ok", "sandbox_ready": True})
        if "127.0.0.1:9001" in req.full_url:
            started.set()
            allow_finish.wait(timeout=5)
        return _FakeHTTPResponse({
            "verdict": "AC",
            "execution_time_ms": 20,
            "passed_tests": 1,
            "total_tests": 1,
            "compile_output": "",
            "test_results": [{"index": 1, "verdict": "AC", "time_ms": 20, "output": "5\n", "stderr": ""}],
        })

    in_flight_result = {}

    def _run_in_flight():
        in_flight_result["resp"] = client.post(
            "/api/submissions/judge",
            json={"problem_id": test_env["p1_id"], "language": "python3", "source_code": "print(5)"},
            headers=test_env["student_headers"],
        )

    with patch("urllib.request.urlopen", side_effect=slow_urlopen):
        t = threading.Thread(target=_run_in_flight)
        t.start()
        assert started.wait(timeout=3), "In-flight request did not reach VPS judge"

        # Toggle VPS Judging Mode OFF while first submission is still running
        toggle_resp = client.put(
            "/api/admin/judge-settings",
            json={"vps_judging_mode": False},
            headers=test_env["admin_headers"],
        )
        assert toggle_resp.status_code == 200
        assert toggle_resp.json()["active_mode"] == "home"

        # A new submission now routes to Home judge immediately
        new_resp = client.post(
            "/api/submissions/judge",
            json={"problem_id": test_env["p2_id"], "language": "python3", "source_code": "print(20)"},
            headers=test_env["student_headers"],
        )
        assert new_resp.status_code == 201
        assert "http://home-judge:9000/judge" in called_urls

        # Let the in-flight VPS submission finish -> must succeed cleanly!
        allow_finish.set()
        t.join(timeout=5)
        assert in_flight_result["resp"].status_code == 201
        assert in_flight_result["resp"].json()["verdict"] == "AC"


def test_vps_worker_fifo_queue_concurrency_and_sandbox_guard(monkeypatch):
    # 1. Verify compiler/language parity with home judge worker
    assert vps_judge_server.SUPPORTED_LANGUAGES == {
        "cpp14", "cpp14_themis",
        "cpp17", "cpp17_themis",
        "cpp20", "cpp20_themis",
        "cpp26", "cpp26_themis",
        "python3",
    }

    # 2. Verify strict concurrency=1 + FIFO queue ordering + queue full rejection
    q = vps_judge_server.JobQueueManager(max_concurrent=1, max_queue_size=2)
    order = []
    q.acquire(timeout=1.0)
    assert q.stats()["active_jobs"] == 1
    assert q.stats()["queued_jobs"] == 0

    def waiter(name: str):
        q.acquire(timeout=2.0)
        order.append(name)
        time.sleep(0.02)
        q.release()

    t1 = threading.Thread(target=waiter, args=("first",))
    t2 = threading.Thread(target=waiter, args=("second",))
    t1.start()
    time.sleep(0.05)
    t2.start()
    time.sleep(0.05)

    assert q.stats()["active_jobs"] == 1
    assert q.stats()["queued_jobs"] == 2

    # 3rd waiter exceeds max_queue_size=2 -> immediate QueueFullError
    with pytest.raises(vps_judge_server.QueueFullError):
        q.acquire(timeout=0.5)

    # Release initial slot -> waiters run in strict FIFO order
    q.release()
    t1.join(timeout=3)
    t2.join(timeout=3)
    assert order == ["first", "second"]
    assert q.stats()["active_jobs"] == 0
    assert q.stats()["queued_jobs"] == 0

    # 3. Verify VPS worker refuses execution when sandbox is unavailable (never runs on host)
    monkeypatch.setattr(vps_judge_server, "SANDBOX_ROOTFS", "/nonexistent/lvtoj-rootfs")
    worker_client = TestClient(vps_judge_server.app)
    h = worker_client.get("/health")
    assert h.status_code == 200
    assert h.json()["sandbox_ready"] is False
    assert h.json()["status"] == "degraded"

    r = worker_client.post(
        "/judge",
        json={
            "language": "python3",
            "source_code": "print(1)",
            "test_cases": [{"input_data": "", "expected_output": "1"}],
        },
    )
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "SANDBOX_UNAVAILABLE"
