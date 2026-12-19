import json
from unittest.mock import MagicMock, patch
import urllib.error

from fastapi.testclient import TestClient

from app import config
from app.auth import create_access_token, hash_password
from app.database import SessionLocal
from app.main import app
from app.models import Submission, User

client = TestClient(app)


def _ensure_student_token() -> str:
    db = SessionLocal()
    try:
        u = db.query(User).filter(User.username == "pg_test_user").first()
        if not u:
            u = User(
                active_session_token="fixture-session",
                username="pg_test_user",
                password_hash=hash_password("secret123"),
                role="student",
                is_approved=True,
                is_banned=False,
            )
            db.add(u)
            db.commit()
            db.refresh(u)
        elif not u.active_session_token:
            u.active_session_token = "fixture-session"
            db.commit()
            db.refresh(u)
        return create_access_token(u, jti=u.active_session_token)
    finally:
        db.close()


def test_playground_languages_endpoint():
    res = client.get("/api/playground/languages")
    assert res.status_code == 200
    data = res.json()
    ids = [l["id"] for l in data["languages"]]
    assert ids == [
        "cpp14", "cpp14_themis", "cpp17", "cpp17_themis", "cpp20", "cpp20_themis", "cpp26", "cpp26_themis", "python3"
    ]


def test_playground_run_requires_auth():
    res = client.post(
        "/api/playground/run",
        json={"language": "cpp17", "source_code": "int main(){return 0;}", "stdin": ""},
    )
    assert res.status_code == 401


def test_playground_run_rejects_invalid_language():
    token = _ensure_student_token()
    res = client.post(
        "/api/playground/run",
        headers={"Authorization": f"Bearer {token}"},
        json={"language": "java", "source_code": "class Main{}", "stdin": ""},
    )
    assert res.status_code == 422


def test_playground_run_no_submission_created_and_handles_downtime():
    token = _ensure_student_token()
    db = SessionLocal()
    before_count = db.query(Submission).count()
    db.close()

    mock_resp = MagicMock()
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.read.return_value = json.dumps({
        "status": "OK",
        "exit_code": 0,
        "stdout": "42\n",
        "stderr": "",
        "stdout_truncated": False,
        "stderr_truncated": False,
        "compile_output": "",
        "execution_time_ms": 12,
        "memory_kb": 2048,
        "compiler_version": "g++ (GCC) 14.2.0 (-std=c++26)",
    }).encode("utf-8")

    with patch.object(config, "JUDGE_SERVER_URL", "http://127.0.0.1:9000"):
        with patch("urllib.request.urlopen", return_value=mock_resp):
            res = client.post(
                "/api/playground/run",
                headers={"Authorization": f"Bearer {token}"},
                json={"language": "cpp26", "source_code": "int main(){return 0;}", "stdin": "42"},
            )
    assert res.status_code == 200
    assert res.json()["status"] == "OK"
    assert res.json()["stdout"] == "42\n"

    db = SessionLocal()
    after_count = db.query(Submission).count()
    db.close()
    assert after_count == before_count

    with patch.object(config, "JUDGE_SERVER_URL", "http://127.0.0.1:9000"):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Connection refused")):
            down_res = client.post(
                "/api/playground/run",
                headers={"Authorization": f"Bearer {token}"},
                json={"language": "cpp17", "source_code": "int main(){return 0;}", "stdin": ""},
            )
    assert down_res.status_code == 502

    with patch.object(config, "JUDGE_SERVER_URL", ""):
        unconf_res = client.post(
            "/api/playground/run",
            headers={"Authorization": f"Bearer {token}"},
            json={"language": "cpp17", "source_code": "int main(){return 0;}", "stdin": ""},
        )
    assert unconf_res.status_code == 501
