import unittest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app
from app.database import Base, get_db
from app.models import User, Problem
from app.auth import hash_password, create_access_token


class TestModerationPrivacy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # In-memory test sqlite database
        cls.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        cls.TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        Base.metadata.create_all(bind=cls.engine)

        def override_get_db():
            db = cls.TestingSessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        Base.metadata.drop_all(bind=cls.engine)
        app.dependency_overrides.clear()

    def setUp(self):
        self.db = self.TestingSessionLocal()
        # Seed test student and problem
        self.student = self.db.query(User).filter(User.username == "student_test").first()
        if not self.student:
            self.student = User(
                active_session_token="fixture-session",
                username="student_test",
                password_hash=hash_password("pass123"),
                role="student",
                is_banned=False,
            )
            self.db.add(self.student)

        self.problem = self.db.query(Problem).filter(Problem.code == "TESTPROB").first()
        if not self.problem:
            self.problem = Problem(
                code="TESTPROB",
                title="Test Problem",
                statement_md="Content",
                is_public=True,
            )
            self.db.add(self.problem)
        self.db.commit()
        self.token = create_access_token(self.student, jti=self.student.active_session_token)
        self.auth_headers = {"Authorization": f"Bearer {self.token}"}

    def tearDown(self):
        self.db.close()

    def test_a_vulgar_comment_rejected_account_unchanged(self):
        """(a) Binh luan co tu tuc bi tu choi (HTTP 400) va trang thai tai khoan khong doi."""
        payload = {"content": "Bai nay ngu nhu cc dmm"}
        resp = self.client.post(
            f"/api/problems/{self.problem.id}/comments",
            json=payload,
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("chưa thể đăng do chứa từ ngữ chưa phù hợp", resp.json()["detail"])

        # Verify account state is completely UNCHANGED (not banned, role student)
        self.db.refresh(self.student)
        self.assertFalse(self.student.is_banned)
        self.assertEqual(self.student.role, "student")

    def test_b_normal_comment_accepted(self):
        """(b) Binh luan binh thuong co 'vi du', 'buoi hoc' duoc dang (HTTP 201)."""
        payload = {"content": "Thầy ơi cho em hỏi ví dụ 1 trong buổi học sáng nay với ạ?"}
        resp = self.client.post(
            f"/api/problems/{self.problem.id}/comments",
            json=payload,
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["content"], payload["content"])

    def test_c_zero_groq_network_calls_in_comments_and_register(self):
        """(c) Trong luong binh luan va dang ky, so lan goi Groq = 0 (dung mock de dem)."""
        with patch("urllib.request.urlopen") as mock_url:
            # Test comment post
            self.client.post(
                f"/api/problems/{self.problem.id}/comments",
                json={"content": "Em chào thầy ạ"},
                headers=self.auth_headers,
            )
            # Test vulgar comment reject
            self.client.post(
                f"/api/problems/{self.problem.id}/comments",
                json={"content": "dm dmm"},
                headers=self.auth_headers,
            )
            # Test register new user
            self.client.post(
                "/api/auth/register",
                json={"username": "new_student_99", "password": "securepassword123"},
            )

            # Assert ZERO network requests made (local server moderation for user interactions)
            self.assertEqual(mock_url.call_count, 0)

    def test_d_no_remaining_endpoint_sends_username_to_groq(self):
        """(d) Khong co endpoint nao con lai gui username ra Groq."""
        # Inspect all registered API routes: verify none mentions groq username scanning
        all_routes = [route.path for route in app.routes]
        self.assertNotIn("/api/users/scan-usernames-groq", all_routes)
        self.assertNotIn("/api/users/check-username-groq", all_routes)

        # Verify scan-usernames-groq and check-username-groq are completely REMOVED from routing
        resp_scan = self.client.post("/api/users/scan-usernames-groq", json={}, headers=self.auth_headers)
        self.assertIn(resp_scan.status_code, [404, 405])

        resp_check = self.client.post("/api/users/check-username-groq", json={"username": "test"}, headers=self.auth_headers)
        self.assertIn(resp_check.status_code, [404, 405])


if __name__ == "__main__":
    unittest.main()
