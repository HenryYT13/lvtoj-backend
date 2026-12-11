import pytest
from fastapi.testclient import TestClient

from app.auth import create_access_token, hash_password
from app.database import SessionLocal
from app.main import app
from app.models import ConsentRecord, PrivacyRequest, Problem, Submission, User


@pytest.fixture
def db_and_client():
    client = TestClient(app)
    db = SessionLocal()
    usernames = ["child_u16", "minor_1617", "adult_18", "other_viewer"]
    for uname in usernames:
        u = db.query(User).filter(User.username == uname).first()
        if u:
            db.delete(u)
    p = db.query(Problem).filter(Problem.code == "PRIVTEST1").first()
    if p:
        db.delete(p)
    db.commit()
    yield client, db
    for uname in usernames:
        u = db.query(User).filter(User.username == uname).first()
        if u:
            db.delete(u)
    p = db.query(Problem).filter(Problem.code == "PRIVTEST1").first()
    if p:
        db.delete(p)
    db.query(PrivacyRequest).filter(PrivacyRequest.username_snapshot == "[deleted]").delete()
    db.commit()
    db.close()


def test_under_16_registration_and_guardian_acknowledgment(db_and_client):
    client, db = db_and_client
    # Under 16 without guardian_acknowledged -> 400
    r_fail = client.post(
        "/api/auth/register",
        json={
            "username": "child_u16",
            "password": "password123",
            "accepted_privacy": True,
            "accepted_terms": True,
            "age_band": "under_16",
            "guardian_acknowledged": False,
        },
    )
    assert r_fail.status_code == 400

    # Under 16 with guardian_acknowledged -> 201 + privacy-protective defaults
    r_ok = client.post(
        "/api/auth/register",
        json={
            "username": "child_u16",
            "password": "password123",
            "accepted_privacy": True,
            "accepted_terms": True,
            "age_band": "under_16",
            "guardian_acknowledged": True,
        },
    )
    assert r_ok.status_code == 201
    data = r_ok.json()
    assert data["user"]["age_band"] == "under_16"
    assert data["user"]["public_profile"] is False
    assert data["user"]["guardian_acknowledged"] is True

    u = db.query(User).filter(User.username == "child_u16").first()
    consents = db.query(ConsentRecord).filter(ConsentRecord.user_id == u.id).all()
    purposes = {c.purpose for c in consents}
    assert {"privacy_policy", "terms_of_service", "guardian_acknowledgment"}.issubset(purposes)


def test_minor_profile_privacy_and_submission_idor_protection(db_and_client):
    client, db = db_and_client
    child = User(
        username="child_u16",
        password_hash=hash_password("pw123456"),
        role="student",
        is_approved=True,
        age_band="under_16",
        public_profile=False,
    )
    viewer = User(
        username="other_viewer",
        password_hash=hash_password("pw123456"),
        role="student",
        is_approved=True,
        age_band="16_17",
        public_profile=True,
    )
    prob = Problem(code="PRIVTEST1", title="Privacy Test", statement_md="Test", is_public=True)
    db.add_all([child, viewer, prob])
    db.commit()
    db.refresh(child)
    db.refresh(viewer)
    db.refresh(prob)

    sub_priv = Submission(
        user_id=child.id,
        problem_id=prob.id,
        language="python3",
        source_code="print('secret_student_code')",
        verdict="AC",
        is_shared=False,
    )
    sub_pub = Submission(
        user_id=child.id,
        problem_id=prob.id,
        language="python3",
        source_code="print('shared_ac_code')",
        verdict="AC",
        is_shared=True,
    )
    db.add_all([sub_priv, sub_pub])
    db.commit()
    db.refresh(sub_priv)
    db.refresh(sub_pub)

    # Directory hides private under_16 profile
    dir_res = client.get("/api/users/directory")
    assert dir_res.status_code == 200
    assert all(row["username"] != "child_u16" for row in dir_res.json())

    # Other user cannot view child's private profile
    viewer_hdr = {"Authorization": f"Bearer {create_access_token(viewer)}"}
    child_hdr = {"Authorization": f"Bearer {create_access_token(child)}"}
    assert client.get("/api/users/profile/child_u16", headers=viewer_hdr).status_code == 403
    assert client.get("/api/users/profile/child_u16", headers=child_hdr).status_code == 200

    # Private submission source code is redacted for non-owner
    sub_res = client.get(f"/api/submissions/{sub_priv.id}", headers=viewer_hdr)
    assert sub_res.status_code == 200
    assert "secret_student_code" not in sub_res.json()["source_code"]

    # Owner can view their own source code
    owner_sub_res = client.get(f"/api/submissions/{sub_priv.id}", headers=child_hdr)
    assert owner_sub_res.status_code == 200
    assert "secret_student_code" in owner_sub_res.json()["source_code"]

    # Shared AC submission source code is viewable
    shared_res = client.get(f"/api/submissions/{sub_pub.id}", headers=viewer_hdr)
    assert shared_res.status_code == 200
    assert "shared_ac_code" in shared_res.json()["source_code"]


def test_data_export_privacy_request_and_self_delete(db_and_client):
    client, db = db_and_client
    u = User(
        username="adult_18",
        password_hash=hash_password("pw123456"),
        role="student",
        is_approved=True,
        age_band="18_plus",
        public_profile=True,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    hdr = {"Authorization": f"Bearer {create_access_token(u)}"}

    # Export data
    exp = client.get("/api/users/me/data-export", headers=hdr)
    assert exp.status_code == 200
    assert exp.json()["account"]["username"] == "adult_18"

    # Submit guardian/privacy request
    req = client.post(
        "/api/users/me/privacy-requests",
        json={"request_type": "stop_processing", "requester_role": "user", "details": "Test restriction"},
        headers=hdr,
    )
    assert req.status_code == 201
    assert req.json()["status"] == "pending"

    # Wrong password on self-delete -> 401
    bad_del = client.post(
        "/api/users/me/delete-account",
        json={"confirm_username": "adult_18", "password": "wrongpassword"},
        headers=hdr,
    )
    assert bad_del.status_code == 401

    # Correct password on self-delete -> 200 and user deleted
    ok_del = client.post(
        "/api/users/me/delete-account",
        json={"confirm_username": "adult_18", "password": "pw123456", "reason": "Leaving"},
        headers=hdr,
    )
    assert ok_del.status_code == 200
    assert db.query(User).filter(User.username == "adult_18").first() is None
