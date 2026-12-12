import unittest
from fastapi.testclient import TestClient

from app.main import app
from app.database import SessionLocal
from app.models import Exam, ExamProblem, Problem, Submission, TestCase, User
from app.auth import create_access_token, hash_password


class TestNewFeatures(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.db = SessionLocal()
        # Clean up any leftover test users/problems/exams from previous runs
        for uname in ("nf_admin", "nf_pending", "nf_other", "nf_team1", "nf_team2"):
            u = self.db.query(User).filter(User.username == uname).first()
            if u:
                self.db.delete(u)
        for pcode in ("NF_PUB", "NF_LOCKED"):
            p = self.db.query(Problem).filter(Problem.code == pcode).first()
            if p:
                self.db.delete(p)
        ex = self.db.query(Exam).filter(Exam.code == "NF_EXAM_LOCKED").first()
        if ex:
            self.db.delete(ex)
        self.db.commit()

        self.admin = User(
            active_session_token="fixture-session",
            username="nf_admin",
            password_hash=hash_password("adminpass123"),
            role="admin",
            team_role="Khác",
            is_approved=True,
        )
        self.other = User(
            active_session_token="fixture-session",
            username="nf_other",
            password_hash=hash_password("otherpass123"),
            role="student",
            team_role="Khác",
            is_approved=True,
        )
        self.team1 = User(
            active_session_token="fixture-session",
            username="nf_team1",
            password_hash=hash_password("team1pass123"),
            role="student",
            team_role="H/S đội tuyển LVT",
            is_approved=True,
        )
        self.team2 = User(
            active_session_token="fixture-session",
            username="nf_team2",
            password_hash=hash_password("team2pass123"),
            role="student",
            team_role="H/S đội tuyển LVT",
            is_approved=True,
        )
        self.db.add_all([self.admin, self.other, self.team1, self.team2])
        self.db.flush()

        self.pub_prob = Problem(
            code="NF_PUB",
            title="Public Problem",
            statement_md="Test",
            is_public=True,
            test_cases=[TestCase(input_data="1\n", expected_output="1\n", is_sample=True)],
        )
        self.locked_prob = Problem(
            code="NF_LOCKED",
            title="Locked DT LVT Problem",
            statement_md="Secret",
            is_public=True,
            allowed_role="H/S đội tuyển LVT",
            test_cases=[TestCase(input_data="2\n", expected_output="2\n", is_sample=True)],
        )
        self.db.add_all([self.pub_prob, self.locked_prob])
        self.db.flush()

        self.locked_exam = Exam(
            code="NF_EXAM_LOCKED",
            title="DT LVT Exam",
            category="Đề luyện Đội tuyển",
            scope="Toàn quốc",
            year=2026,
            is_public=True,
            allowed_role="H/S đội tuyển LVT",
        )
        self.db.add(self.locked_exam)
        self.db.flush()
        self.db.add(ExamProblem(exam_id=self.locked_exam.id, problem_id=self.locked_prob.id, points=10.0, order_index=0))
        self.db.commit()

        self.admin_hdr = {"Authorization": f"Bearer {create_access_token(self.admin, jti=self.admin.active_session_token)}"}
        self.other_hdr = {"Authorization": f"Bearer {create_access_token(self.other, jti=self.other.active_session_token)}"}
        self.team1_hdr = {"Authorization": f"Bearer {create_access_token(self.team1, jti=self.team1.active_session_token)}"}
        self.team2_hdr = {"Authorization": f"Bearer {create_access_token(self.team2, jti=self.team2.active_session_token)}"}

    def tearDown(self):
        for uname in ("nf_admin", "nf_pending", "nf_other", "nf_team1", "nf_team2"):
            u = self.db.query(User).filter(User.username == uname).first()
            if u:
                self.db.delete(u)
        for pcode in ("NF_PUB", "NF_LOCKED"):
            p = self.db.query(Problem).filter(Problem.code == pcode).first()
            if p:
                self.db.delete(p)
        ex = self.db.query(Exam).filter(Exam.code == "NF_EXAM_LOCKED").first()
        if ex:
            self.db.delete(ex)
        self.db.commit()
        self.db.close()

    def test_1_registration_requires_admin_approval(self):
        # Must fail if accepted_privacy is False
        r_fail = self.client.post("/api/auth/register", json={"username": "nf_pending", "password": "password123"})
        self.assertEqual(r_fail.status_code, 400)

        r = self.client.post(
            "/api/auth/register",
            json={"username": "nf_pending", "password": "password123", "accepted_privacy": True, "accepted_terms": True},
        )
        self.assertEqual(r.status_code, 201)
        data = r.json()
        self.assertTrue(data["pending"])
        uid = data["user"]["id"]

        # Login before approval must fail with 403
        login_r = self.client.post("/api/auth/login", data={"username": "nf_pending", "password": "password123"})
        self.assertEqual(login_r.status_code, 403)

        # Admin approves
        app_r = self.client.post(f"/api/users/{uid}/approve", headers=self.admin_hdr)
        self.assertEqual(app_r.status_code, 200)
        self.assertTrue(app_r.json()["is_approved"])

        # Login after approval succeeds
        login_ok = self.client.post("/api/auth/login", data={"username": "nf_pending", "password": "password123"})
        self.assertEqual(login_ok.status_code, 200)
        self.assertIn("access_token", login_ok.json())

    def test_2_temp_lock_allows_read_blocks_judge_and_submit(self):
        r = self.client.post(f"/api/users/{self.other.id}/temp-lock", json={"hours": 2.0}, headers=self.admin_hdr)
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(r.json()["locked_until"])

        # Can still access problem statement
        get_p = self.client.get(f"/api/problems/{self.pub_prob.id}", headers=self.other_hdr)
        self.assertEqual(get_p.status_code, 200)

        # Cannot fetch judge tests
        jt = self.client.get(f"/api/problems/{self.pub_prob.id}/judge-tests", headers=self.other_hdr)
        self.assertEqual(jt.status_code, 403)

        # Cannot submit
        sub = self.client.post(
            "/api/submissions",
            json={
                "problem_id": self.pub_prob.id,
                "language": "cpp17",
                "source_code": "int main(){}",
                "verdict": "AC",
                "execution_time_ms": 10,
                "passed_tests": 1,
                "total_tests": 1,
            },
            headers=self.other_hdr,
        )
        self.assertEqual(sub.status_code, 403)

        # Unlock with 0 hours
        u = self.client.post(f"/api/users/{self.other.id}/temp-lock", json={"hours": 0}, headers=self.admin_hdr)
        self.assertEqual(u.status_code, 200)
        self.assertIsNone(u.json()["locked_until"])

    def test_3_role_locking_visibility_and_code_privacy(self):
        # Normal lists hide locked problem & exam
        probs = self.client.get("/api/problems", headers=self.team1_hdr).json()
        self.assertFalse(any(p["code"] == "NF_LOCKED" for p in probs))

        exams = self.client.get("/api/exams", headers=self.team1_hdr).json()["items"]
        self.assertFalse(any(e["code"] == "NF_EXAM_LOCKED" for e in exams))

        # Other user cannot access locked problem, exam, judge-tests, or dt_lvt endpoints
        self.assertEqual(self.client.get(f"/api/problems/{self.locked_prob.id}", headers=self.other_hdr).status_code, 403)
        self.assertEqual(self.client.get(f"/api/exams/{self.locked_exam.id}", headers=self.other_hdr).status_code, 403)
        self.assertEqual(self.client.get("/api/submissions?dt_lvt=1", headers=self.other_hdr).status_code, 403)

        # Team1 user CAN access dt_lvt exams, problems, and submit
        dt_exams = self.client.get("/api/exams?dt_lvt=1", headers=self.team1_hdr)
        self.assertEqual(dt_exams.status_code, 200)
        self.assertTrue(any(e["code"] == "NF_EXAM_LOCKED" for e in dt_exams.json()["items"]))

        sub_r = self.client.post(
            "/api/submissions",
            json={
                "problem_id": self.locked_prob.id,
                "language": "cpp17",
                "source_code": "// secret code",
                "verdict": "AC",
                "execution_time_ms": 15,
                "passed_tests": 1,
                "total_tests": 1,
            },
            headers=self.team1_hdr,
        )
        self.assertEqual(sub_r.status_code, 201)
        sid = sub_r.json()["id"]

        # Locked submission does NOT appear in normal /api/submissions
        normal_subs = self.client.get("/api/submissions", headers=self.team1_hdr).json()
        self.assertFalse(any(s["id"] == sid for s in normal_subs))

        # Appears in /api/submissions?dt_lvt=1 for team2
        dt_subs = self.client.get("/api/submissions?dt_lvt=1", headers=self.team2_hdr).json()
        self.assertTrue(any(s["id"] == sid for s in dt_subs))

        # Team2 CANNOT view team1's source code; team1 & admin CAN
        self.assertEqual(self.client.get(f"/api/submissions/{sid}", headers=self.team2_hdr).status_code, 403)
        self.assertEqual(self.client.get(f"/api/submissions/{sid}", headers=self.team1_hdr).status_code, 200)
        self.assertEqual(self.client.get(f"/api/submissions/{sid}", headers=self.admin_hdr).status_code, 200)

        # Non-admin cannot delete submission; admin can
        self.assertEqual(self.client.delete(f"/api/submissions/{sid}", headers=self.team1_hdr).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/submissions/{sid}", headers=self.admin_hdr).status_code, 204)

    def test_4_about_me_profile(self):
        r = self.client.patch(
            "/api/users/me/about",
            json={"about_me": "Hello! $E = mc^2$"},
            headers=self.other_hdr,
        )
        self.assertEqual(r.status_code, 200)
        prof = self.client.get("/api/users/profile/nf_other").json()
        self.assertEqual(prof["about_me"], "Hello! $E = mc^2$")
