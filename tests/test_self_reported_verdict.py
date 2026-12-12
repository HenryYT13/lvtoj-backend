import unittest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import config
from app.auth import create_access_token, hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Problem, Submission, User


class TestSelfReportedVerdictAndRanking(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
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
        self.student = self.db.query(User).filter(User.username == "self_report_student").first()
        if not self.student:
            self.student = User(
                active_session_token="fixture-session",
                username="self_report_student",
                password_hash=hash_password("pass123"),
                role="student",
                is_banned=False,
            )
            self.db.add(self.student)
            self.db.commit()
            self.db.refresh(self.student)

        self.problem = self.db.query(Problem).filter(Problem.code == "SR_TEST_1").first()
        if not self.problem:
            self.problem = Problem(code="SR_TEST_1", title="Self Report Test", statement_md="Test")
            self.db.add(self.problem)
            self.db.commit()
            self.db.refresh(self.problem)

        self.auth_headers = {"Authorization": f"Bearer {create_access_token(self.student, jti=self.student.active_session_token)}"}

    def tearDown(self):
        self.db.close()

    def test_new_submission_has_client_verdict_source_and_note(self):
        resp = self.client.post(
            "/api/submissions",
            json={
                "problem_id": self.problem.id,
                "language": "python3",
                "source_code": "print(1)",
                "verdict": "AC",
                "execution_time_ms": 10,
                "passed_tests": 1,
                "total_tests": 1,
            },
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        data = resp.json()
        self.assertEqual(data["verdict_source"], "client")
        self.assertEqual(data["note"], "Kết quả do trình duyệt tự báo, chưa được kiểm chứng trên máy chủ.")

        # Verify GET list and detail also return verdict_source and note
        list_resp = self.client.get("/api/submissions")
        self.assertEqual(list_resp.status_code, 200)
        self.assertTrue(len(list_resp.json()) >= 1)
        self.assertEqual(list_resp.json()[0]["verdict_source"], "client")
        self.assertIn("note", list_resp.json()[0])

        detail_resp = self.client.get(f"/api/submissions/{data['id']}")
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(detail_resp.json()["verdict_source"], "client")
        self.assertEqual(
            detail_resp.json()["note"],
            "Kết quả do trình duyệt tự báo, chưa được kiểm chứng trên máy chủ.",
        )

    def test_spoofed_verdict_source_server_is_ignored_or_rejected(self):
        resp = self.client.post(
            "/api/submissions",
            json={
                "problem_id": self.problem.id,
                "language": "python3",
                "source_code": "print(2)",
                "verdict": "AC",
                "verdict_source": "server",
                "execution_time_ms": 5,
                "passed_tests": 1,
                "total_tests": 1,
            },
            headers=self.auth_headers,
        )
        self.assertIn(resp.status_code, (201, 400), resp.text)
        if resp.status_code == 201:
            data = resp.json()
            self.assertEqual(data["verdict_source"], "client")
            row = self.db.get(Submission, data["id"])
            self.assertEqual(row.verdict_source, "client")

    def test_ranking_disabled_by_default_returns_no_user_list(self):
        old_val = config.RANKING_ENABLED
        config.RANKING_ENABLED = False
        try:
            resp = self.client.get("/api/leaderboard")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertIsInstance(body, dict)
            self.assertIs(body.get("enabled"), False)
            self.assertIn("message", body)
            self.assertNotIn("users", body)
        finally:
            config.RANKING_ENABLED = old_val
