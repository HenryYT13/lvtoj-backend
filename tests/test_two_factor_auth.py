import json
import pyotp
import pytest
from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models import User
from app.auth import hash_password, create_access_token


@pytest.fixture
def client_and_db():
    client = TestClient(app)
    db = SessionLocal()

    # Clean up test user if exists
    existing = db.query(User).filter(User.username == "student_2fa").first()
    if existing:
        db.delete(existing)
        db.commit()

    user = User(
        active_session_token="fixture-session",
        username="student_2fa",
        password_hash=hash_password("password123"),
        role="student",
        is_approved=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    yield client, db, user

    # Cleanup
    u = db.query(User).filter(User.username == "student_2fa").first()
    if u:
        db.delete(u)
        db.commit()
    db.close()


def test_totp_and_zalo_2fa_lifecycle(client_and_db):
    client, db, user = client_and_db

    token = create_access_token(user, jti=user.active_session_token)
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Check 2FA status initially (disabled)
    res = client.get("/api/auth/2fa/status", headers=headers)
    assert res.status_code == 200
    data = res.json()
    assert data["two_factor_enabled"] is False
    assert data["totp_enabled"] is False
    assert data["zalo_2fa_enabled"] is False

    # 2. Setup TOTP
    res = client.post("/api/auth/2fa/totp/setup", headers=headers)
    assert res.status_code == 200
    setup_data = res.json()
    assert "secret" in setup_data
    assert "otpauth_url" in setup_data
    assert "<svg" in setup_data["qr_code_svg"]
    secret = setup_data["secret"]

    # 3. Try enabling with wrong code -> 400
    res = client.post("/api/auth/2fa/totp/enable", json={"code": "000000"}, headers=headers)
    assert res.status_code == 400

    # 4. Enable with valid code
    valid_code = pyotp.TOTP(secret).now()
    res = client.post("/api/auth/2fa/totp/enable", json={"code": valid_code}, headers=headers)
    assert res.status_code == 200
    enable_data = res.json()
    assert enable_data["status"] == "ok"
    assert len(enable_data["backup_codes"]) == 8
    backup_codes = enable_data["backup_codes"]

    # Check status now shows enabled
    res = client.get("/api/auth/2fa/status", headers=headers)
    assert res.json()["two_factor_enabled"] is True
    assert res.json()["totp_enabled"] is True
    assert res.json()["remaining_backup_codes"] == 8

    # 5. Test Login requires 2FA
    login_res = client.post(
        "/api/auth/login",
        data={"username": "student_2fa", "password": "password123"},
    )
    assert login_res.status_code == 200
    login_data = login_res.json()
    assert login_data["two_factor_required"] is True
    assert "temp_token" in login_data
    assert "totp" in login_data["methods"]
    temp_token = login_data["temp_token"]

    # 6. Verify login with wrong 2FA code -> 400
    res = client.post("/api/auth/2fa/verify-login", json={"temp_token": temp_token, "code": "999999"})
    assert res.status_code == 400

    # 7. Verify login with valid TOTP code -> 200 and access_token issued
    curr_totp = pyotp.TOTP(secret).now()
    res = client.post("/api/auth/2fa/verify-login", json={"temp_token": temp_token, "code": curr_totp})
    assert res.status_code == 200
    res_data = res.json()
    assert "access_token" in res_data
    assert res_data["user"]["username"] == "student_2fa"

    # 8. Test Login with Backup Code
    login_res = client.post(
        "/api/auth/login",
        data={"username": "student_2fa", "password": "password123"},
    )
    temp_token_2 = login_res.json()["temp_token"]
    test_backup_code = backup_codes[0]

    # Use first backup code
    res = client.post("/api/auth/2fa/verify-login", json={"temp_token": temp_token_2, "code": test_backup_code})
    assert res.status_code == 200
    assert "access_token" in res.json()
    new_token = res.json()["access_token"]
    headers = {"Authorization": f"Bearer {new_token}"}

    # Ensure the used backup code cannot be used again
    login_res = client.post(
        "/api/auth/login",
        data={"username": "student_2fa", "password": "password123"},
    )
    temp_token_3 = login_res.json()["temp_token"]
    res = client.post("/api/auth/2fa/verify-login", json={"temp_token": temp_token_3, "code": test_backup_code})
    assert res.status_code == 400

    # Remaining backup codes should now be 7
    res = client.get("/api/auth/2fa/status", headers=headers)
    assert res.status_code == 200
    assert res.json()["remaining_backup_codes"] == 7

    # 9. Test Zalo Bot 2FA setup & Webhook linking
    z_res = client.post("/api/auth/2fa/zalo/setup", headers=headers)
    assert z_res.status_code == 200
    link_code = z_res.json()["link_code"]
    assert link_code.startswith("LVT-")

    # Simulate webhook from Zalo Bot: user sends "/link LVT-XXXXXX"
    webhook_res = client.post(
        "/api/auth/2fa/zalo/webhook",
        json={
            "message": {
                "chat": {"id": "zalo_chat_12345678"},
                "text": f"/link {link_code}",
            }
        },
    )
    assert webhook_res.status_code == 200
    assert webhook_res.json()["status"] == "linked"

    # Check status: Zalo 2FA is now enabled
    res = client.get("/api/auth/2fa/status", headers=headers)
    assert res.json()["zalo_2fa_enabled"] is True
    assert res.json()["zalo_chat_id_masked"] is not None

    # 10. Test Disabling 2FA
    res = client.post("/api/auth/2fa/disable", json={"password": "password123"}, headers=headers)
    assert res.status_code == 200
    assert res.json()["status"] == "ok"

    res = client.get("/api/auth/2fa/status", headers=headers)
    assert res.json()["two_factor_enabled"] is False
    assert res.json()["totp_enabled"] is False
    assert res.json()["zalo_2fa_enabled"] is False

    # Normal login now does not require 2FA
    login_res = client.post(
        "/api/auth/login",
        data={"username": "student_2fa", "password": "password123"},
    )
    assert login_res.status_code == 200
    assert "access_token" in login_res.json()
    assert login_res.json().get("two_factor_required", False) is False


def test_google_login_requires_2fa(client_and_db):
    from unittest.mock import patch
    client, db, _ = client_and_db
    
    existing = db.query(User).filter(User.username == "google_user_2fa").first()
    if existing:
        db.delete(existing)
        db.commit()

    user = User(
        active_session_token="fixture-session",
        username="google_user_2fa",
        password_hash=hash_password("pw123"),
        role="user",
        is_approved=True,
        two_factor_enabled=True,
        totp_enabled=True,
        totp_secret=pyotp.random_base32(),
        google_sub="mock_google_sub_123",
        google_email="test@gmail.com",
    )
    db.add(user)
    db.commit()

    try:
        with patch("app.routers.auth._verify_google_id_token", return_value={"sub": "mock_google_sub_123", "email": "test@gmail.com"}):
            res = client.post("/api/auth/google/login", json={"credential": "mock_token"})
            assert res.status_code == 200
            data = res.json()
            assert data["access_token"] is None
            assert data["two_factor_required"] is True
            assert "totp" in data["methods"]
            result = client.post("/api/auth/2fa/verify-login", json={
                "temp_token": data["temp_token"],
                "code": pyotp.TOTP(user.totp_secret).now(),
            })
            assert result.status_code == 200
            assert result.json()["access_token"]
            assert result.json()["user"]["username"] == "google_user_2fa"
    finally:
        db.delete(user)
        db.commit()


