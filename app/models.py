from datetime import datetime
from typing import List, Optional

from sqlalchemy import String, Text, Integer, Float, Boolean, DateTime, ForeignKey, Index, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    display_name: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    pending_username: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, default=None)
    pending_display_name: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    password_hash: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(16), default="student")  # 'student' | 'admin' | 'banned'
    team_role: Mapped[str] = mapped_column(String(64), default="Khác")  # 'H/S đội tuyển LVT' | 'Khác'
    is_approved: Mapped[bool] = mapped_column(Boolean, default=True)
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    about_me: Mapped[str] = mapped_column(Text, default="")
    avatar_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    pending_avatar_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    google_sub: Mapped[Optional[str]] = mapped_column(String(128), unique=True, nullable=True, default=None)
    google_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, default=None)
    public_favourites: Mapped[bool] = mapped_column(Boolean, default=False)
    active_session_token: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    custom_templates: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    comment_muted_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    two_factor_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    totp_secret: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    pending_totp_secret: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    zalo_2fa_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    zalo_chat_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    zalo_link_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, default=None)
    two_factor_backup_codes: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    age_band: Mapped[str] = mapped_column(String(16), default="unknown")  # 'under_16' | '16_17' | '18_plus' | 'unknown'
    public_profile: Mapped[bool] = mapped_column(Boolean, default=True)
    privacy_policy_version: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, default=None)
    terms_version: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, default=None)
    guardian_acknowledged: Mapped[bool] = mapped_column(Boolean, default=False)
    processing_restricted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    @property
    def zalo_chat_id_masked(self) -> Optional[str]:
        if not self.zalo_chat_id:
            return None
        s = str(self.zalo_chat_id)
        if len(s) <= 4:
            return "****"
        return s[:2] + "****" + s[-2:]



class TwoFactorCode(Base):
    __tablename__ = "two_factor_codes"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    code_hash: Mapped[str] = mapped_column(String(128))
    channel: Mapped[str] = mapped_column(String(16), default="zalo")  # 'zalo' | 'login'
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Problem(Base):
    __tablename__ = "problems"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(200))
    title_en: Mapped[Optional[str]] = mapped_column(String(200), nullable=True, default=None)
    statement_md: Mapped[str] = mapped_column(Text, default="")
    statement_md_en: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    difficulty: Mapped[str] = mapped_column(String(16), default="easy")  # easy | medium | hard
    tags: Mapped[str] = mapped_column(String(300), default="")  # comma separated
    category: Mapped[str] = mapped_column(String(64), default="HSG THPT")  # Đợt thi (HSG THPT, TS10, etc.)
    year: Mapped[Optional[int]] = mapped_column(Integer, default=2026, nullable=True, index=True)  # Năm thi
    points: Mapped[float] = mapped_column(Float, default=100.0)  # Điểm số
    is_public: Mapped[bool] = mapped_column(Boolean, default=True)  # Mặc định công khai
    allowed_role: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    time_limit_ms: Mapped[int] = mapped_column(Integer, default=1000)
    memory_limit_mb: Mapped[int] = mapped_column(Integer, default=1024)
    io_filename: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    sample_input: Mapped[str] = mapped_column(Text, default="")
    sample_output: Mapped[str] = mapped_column(Text, default="")
    subtask_config: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    editorial_md: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    ai_hint_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    publish_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    # Test integrity & verification metadata (admin-only fields never exposed in public ProblemOut)
    reference_solution_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    reference_solution_lang: Mapped[Optional[str]] = mapped_column(String(16), nullable=True, default="python3")
    brute_solution_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    brute_solution_lang: Mapped[Optional[str]] = mapped_column(String(16), nullable=True, default="python3")
    validator_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    constraints_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    checker_type: Mapped[str] = mapped_column(String(24), default="exact")  # exact | float | special
    checker_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    checker_tolerance: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=None)
    integrity_status: Mapped[str] = mapped_column(String(16), default="UNVERIFIED", index=True)  # VERIFIED | INVALID | UNVERIFIED
    integrity_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    last_validated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    statement_integrity_status: Mapped[str] = mapped_column(String(16), default="UNVERIFIED", index=True)  # VERIFIED | REPAIRED | NEEDS_REVIEW | INVALID | UNVERIFIED
    statement_integrity_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    statement_last_validated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    target_test_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, default=None)  # None = system default (40)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    test_cases: Mapped[List["TestCase"]] = relationship(
        back_populates="problem", cascade="all, delete-orphan", order_by="TestCase.order_index"
    )
    exam_links: Mapped[List["ExamProblem"]] = relationship(
        back_populates="problem", cascade="all, delete-orphan"
    )


class TestCase(Base):
    __tablename__ = "test_cases"
    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    input_data: Mapped[str] = mapped_column(Text, default="")
    expected_output: Mapped[str] = mapped_column(Text, default="")
    is_sample: Mapped[bool] = mapped_column(Boolean, default=False)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    subtask: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, default=None)
    integrity_status: Mapped[str] = mapped_column(String(16), default="UNVERIFIED", index=True)  # VERIFIED | INVALID | UNVERIFIED
    is_quarantined: Mapped[bool] = mapped_column(Boolean, default=False)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    last_validated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    validation_detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)

    problem: Mapped[Problem] = relationship(back_populates="test_cases")


class Contest(Base):
    __tablename__ = "contests"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    start_time: Mapped[datetime] = mapped_column(DateTime, index=True)
    end_time: Mapped[datetime] = mapped_column(DateTime, index=True)
    password_hash: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)  # Lock bằng mật khẩu
    is_public: Mapped[bool] = mapped_column(Boolean, default=True)
    allowed_role: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    reminded_15m: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    problems: Mapped[List["ContestProblem"]] = relationship(
        back_populates="contest", cascade="all, delete-orphan", order_by="ContestProblem.order_index"
    )
    participants: Mapped[List["ContestParticipant"]] = relationship(
        back_populates="contest", cascade="all, delete-orphan"
    )


class ContestProblem(Base):
    __tablename__ = "contest_problems"
    id: Mapped[int] = mapped_column(primary_key=True)
    contest_id: Mapped[int] = mapped_column(ForeignKey("contests.id", ondelete="CASCADE"), index=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    points: Mapped[float] = mapped_column(Float, default=100.0)
    order_index: Mapped[int] = mapped_column(Integer, default=0)

    contest: Mapped[Contest] = relationship(back_populates="problems")
    problem: Mapped[Problem] = relationship()

    __table_args__ = (UniqueConstraint("contest_id", "problem_id", name="uq_contest_problem"),)


class ContestParticipant(Base):
    __tablename__ = "contest_participants"
    id: Mapped[int] = mapped_column(primary_key=True)
    contest_id: Mapped[int] = mapped_column(ForeignKey("contests.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    contest: Mapped[Contest] = relationship(back_populates="participants")
    user: Mapped[User] = relationship()

    __table_args__ = (UniqueConstraint("contest_id", "user_id", name="uq_contest_participant"),)


class Submission(Base):
    __tablename__ = "submissions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    contest_id: Mapped[Optional[int]] = mapped_column(ForeignKey("contests.id", ondelete="SET NULL"), nullable=True, index=True)
    language: Mapped[str] = mapped_column(String(16))  # 'cpp14' | 'cpp17' | 'cpp20' | 'cpp26' | 'cpp26_themis' | 'python3'
    source_code: Mapped[str] = mapped_column(Text)
    verdict: Mapped[str] = mapped_column(String(8))  # AC WA TLE RTE CE
    verdict_source: Mapped[str] = mapped_column(String(16), default="client")
    execution_time_ms: Mapped[int] = mapped_column(Integer, default=0)
    passed_tests: Mapped[int] = mapped_column(Integer, default=0)
    total_tests: Mapped[int] = mapped_column(Integer, default=0)
    score: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=None)
    subtask_results: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    is_shared: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    user: Mapped[User] = relationship()
    problem: Mapped[Problem] = relationship()
    contest: Mapped[Optional[Contest]] = relationship()

    __table_args__ = (
        Index("ix_sub_user_problem_verdict", "user_id", "problem_id", "verdict"),
        Index("ix_sub_contest_user", "contest_id", "user_id"),
    )


# ==========================================
# EXAMS (Thư viện đề thi - DMOJ / ClueOJ style)
# ==========================================
class Exam(Base):
    __tablename__ = "exams"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(255), index=True)
    category: Mapped[str] = mapped_column(String(64), default="HSG THPT", index=True)
    scope: Mapped[str] = mapped_column(String(64), default="Toàn quốc", index=True)
    organizer: Mapped[str] = mapped_column(String(128), default="")
    year: Mapped[int] = mapped_column(Integer, default=2026, index=True)
    exam_date: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)  # e.g. "2026-06-24" or "24/06/2026"
    description: Mapped[str] = mapped_column(Text, default="")
    is_public: Mapped[bool] = mapped_column(Boolean, default=True)
    allowed_role: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    publish_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    problems: Mapped[List["ExamProblem"]] = relationship(
        back_populates="exam", cascade="all, delete-orphan", order_by="ExamProblem.order_index"
    )


class ExamProblem(Base):
    __tablename__ = "exam_problems"
    id: Mapped[int] = mapped_column(primary_key=True)
    exam_id: Mapped[int] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"), index=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    points: Mapped[float] = mapped_column(Float, default=10.0)
    order_index: Mapped[int] = mapped_column(Integer, default=0)

    exam: Mapped[Exam] = relationship(back_populates="problems")
    problem: Mapped[Problem] = relationship(back_populates="exam_links")

    __table_args__ = (UniqueConstraint("exam_id", "problem_id", name="uq_exam_problem"),)


# ==========================================
# COMMENTS (Bình luận / Thảo luận bài tập)
# ==========================================
class Comment(Base):
    __tablename__ = "comments"
    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    content: Mapped[str] = mapped_column(Text)
    is_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    user: Mapped[User] = relationship()
    problem: Mapped[Problem] = relationship()


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(32), default="info")
    title: Mapped[str] = mapped_column(String(200))
    message: Mapped[str] = mapped_column(Text, default="")
    link: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    user: Mapped[User] = relationship()


class ContestViolation(Base):
    __tablename__ = "contest_violations"
    id: Mapped[int] = mapped_column(primary_key=True)
    contest_id: Mapped[int] = mapped_column(ForeignKey("contests.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    reason: Mapped[str] = mapped_column(String(255), default="")
    problem_id: Mapped[Optional[int]] = mapped_column(ForeignKey("problems.id", ondelete="SET NULL"), nullable=True)
    submission_id: Mapped[Optional[int]] = mapped_column(ForeignKey("submissions.id", ondelete="SET NULL"), nullable=True)
    code_submitted: Mapped[bool] = mapped_column(Boolean, default=False)
    is_unlocked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    contest: Mapped[Contest] = relationship()
    user: Mapped[User] = relationship()


class PushSubscription(Base):
    __tablename__ = "push_subscriptions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(String(255))
    auth: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    user: Mapped[User] = relationship()


class ProblemBookmark(Base):
    __tablename__ = "problem_bookmarks"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    user: Mapped[User] = relationship()
    problem: Mapped[Problem] = relationship()

    __table_args__ = (UniqueConstraint("user_id", "problem_id", name="uq_user_problem_bookmark"),)


class ProblemNote(Base):
    __tablename__ = "problem_notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    content: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    user: Mapped[User] = relationship()
    problem: Mapped[Problem] = relationship()

    __table_args__ = (UniqueConstraint("user_id", "problem_id", name="uq_user_problem_note"),)


class UserBadge(Base):
    __tablename__ = "user_badges"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    badge_key: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(255), default="")
    icon: Mapped[str] = mapped_column(String(16), default="🏅")
    awarded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    user: Mapped[User] = relationship()

    __table_args__ = (UniqueConstraint("user_id", "badge_key", name="uq_user_badge"),)


class ContestClarification(Base):
    __tablename__ = "contest_clarifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    contest_id: Mapped[int] = mapped_column(ForeignKey("contests.id", ondelete="CASCADE"), index=True)
    problem_id: Mapped[Optional[int]] = mapped_column(ForeignKey("problems.id", ondelete="SET NULL"), nullable=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    answered_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)

    contest: Mapped[Contest] = relationship()
    user: Mapped[User] = relationship()
    problem: Mapped[Optional[Problem]] = relationship()


class VirtualContestSession(Base):
    __tablename__ = "virtual_contest_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    contest_id: Mapped[int] = mapped_column(ForeignKey("contests.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    ends_at: Mapped[datetime] = mapped_column(DateTime)

    contest: Mapped[Contest] = relationship()
    user: Mapped[User] = relationship()

    __table_args__ = (UniqueConstraint("contest_id", "user_id", name="uq_virtual_contest_user"),)


class ProblemRevision(Base):
    __tablename__ = "problem_revisions"
    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    editor_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(200))
    statement_md: Mapped[str] = mapped_column(Text, default="")
    subtask_config: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    note: Mapped[str] = mapped_column(String(255), default="Chỉnh sửa đề bài")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    problem: Mapped[Problem] = relationship()
    editor: Mapped[Optional[User]] = relationship()


class UserSession(Base):
    __tablename__ = "user_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    jti: Mapped[str] = mapped_column(String(64), index=True)
    ip_address: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(255), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    user: Mapped[User] = relationship()


class ProblemDifficultyVote(Base):
    __tablename__ = "problem_difficulty_votes"
    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    difficulty: Mapped[str] = mapped_column(String(16))  # easy | medium | hard
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("problem_id", "user_id", name="uq_prob_diff_vote"),)


class ConsentRecord(Base):
    __tablename__ = "consent_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    purpose: Mapped[str] = mapped_column(String(64), index=True)  # 'privacy_policy' | 'terms_of_service' | 'guardian_acknowledgment' | 'public_profile' | 'public_favourites'
    policy_version: Mapped[str] = mapped_column(String(32), default="2026-12-06")
    granted: Mapped[bool] = mapped_column(Boolean, default=True)
    method: Mapped[str] = mapped_column(String(32), default="register_form")  # 'register_form' | 'google_register' | 'settings_toggle' | 'guardian_request'
    age_band_at_time: Mapped[str] = mapped_column(String(16), default="unknown")
    ip_address: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    user: Mapped[User] = relationship()


class PrivacyRequest(Base):
    __tablename__ = "privacy_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    username_snapshot: Mapped[str] = mapped_column(String(64), default="")
    request_type: Mapped[str] = mapped_column(String(32), index=True)  # 'export' | 'withdraw_consent' | 'stop_processing' | 'delete_account' | 'guardian_inquiry'
    requester_role: Mapped[str] = mapped_column(String(16), default="user")  # 'user' | 'guardian'
    guardian_contact: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, default=None)
    details: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # 'pending' | 'in_progress' | 'completed' | 'rejected'
    admin_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)

    user: Mapped[Optional[User]] = relationship()


class SystemSetting(Base):
    __tablename__ = "system_settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)

    editor: Mapped[Optional[User]] = relationship()


class TranslationCache(Base):
    __tablename__ = "translation_cache"
    content_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    title_en: Mapped[str] = mapped_column(String(200), default="")
    statement_md_en: Mapped[str] = mapped_column(Text, default="")
    provider: Mapped[str] = mapped_column(String(32), default="groq")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


# ==========================================
# TEST INTEGRITY & AUTOMATED VALIDATION
# ==========================================
class TestValidationJob(Base):
    __tablename__ = "test_validation_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    trigger: Mapped[str] = mapped_column(String(32), default="manual")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending | running | completed | failed | retry_wait | cancelled
    version_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    auto_repair: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None, index=True)
    requested_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    problem: Mapped[Problem] = relationship()
    requester: Mapped[Optional[User]] = relationship()


class TestIntegrityFinding(Base):
    __tablename__ = "test_integrity_findings"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[Optional[int]] = mapped_column(ForeignKey("test_validation_jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    test_case_id: Mapped[Optional[int]] = mapped_column(ForeignKey("test_cases.id", ondelete="CASCADE"), nullable=True, index=True)
    test_order_index: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="UNVERIFIED", index=True)  # VERIFIED | INVALID | UNVERIFIED
    issue_type: Mapped[str] = mapped_column(String(32), default="ok", index=True)
    original_input_preview: Mapped[str] = mapped_column(Text, default="")
    original_expected_output: Mapped[str] = mapped_column(Text, default="")
    proposed_expected_output: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    evidence_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    repair_state: Mapped[str] = mapped_column(String(24), default="none", index=True)  # none | proposed | staged_contest | applied | quarantined | rolled_back | dismissed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    problem: Mapped[Problem] = relationship()
    test_case: Mapped[Optional[TestCase]] = relationship()


class TestRepairRevision(Base):
    __tablename__ = "test_repair_revisions"
    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    test_case_id: Mapped[Optional[int]] = mapped_column(ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True, index=True)
    finding_id: Mapped[Optional[int]] = mapped_column(ForeignKey("test_integrity_findings.id", ondelete="SET NULL"), nullable=True)
    action: Mapped[str] = mapped_column(String(24), default="repair_output")  # repair_output | quarantine_input | rollback
    original_input_data: Mapped[str] = mapped_column(Text, default="")
    original_expected_output: Mapped[str] = mapped_column(Text, default="")
    new_expected_output: Mapped[str] = mapped_column(Text, default="")
    original_is_quarantined: Mapped[bool] = mapped_column(Boolean, default=False)
    applied_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    applied_automatically: Mapped[bool] = mapped_column(Boolean, default=False)
    evidence_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    rolled_back_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    rolled_back_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    problem: Mapped[Problem] = relationship()


class SubmissionRejudgeLog(Base):
    __tablename__ = "submission_rejudge_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    submission_id: Mapped[int] = mapped_column(ForeignKey("submissions.id", ondelete="CASCADE"), index=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    repair_revision_id: Mapped[Optional[int]] = mapped_column(ForeignKey("test_repair_revisions.id", ondelete="SET NULL"), nullable=True)
    reason: Mapped[str] = mapped_column(String(64), default="test_repair")
    old_verdict: Mapped[str] = mapped_column(String(8), default="")
    new_verdict: Mapped[str] = mapped_column(String(8), default="")
    old_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=None)
    new_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True, default=None)
    old_passed_tests: Mapped[int] = mapped_column(Integer, default=0)
    new_passed_tests: Mapped[int] = mapped_column(Integer, default=0)
    old_total_tests: Mapped[int] = mapped_column(Integer, default=0)
    new_total_tests: Mapped[int] = mapped_column(Integer, default=0)
    rejudged_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    submission: Mapped[Submission] = relationship()
    problem: Mapped[Problem] = relationship()


# ==========================================
# PROBLEM STATEMENT MARKDOWN/LATEX INTEGRITY
# ==========================================
class StatementValidationJob(Base):
    __tablename__ = "statement_validation_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    trigger: Mapped[str] = mapped_column(String(32), default="manual")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending | running | completed | failed | retry_wait | cancelled
    version_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    auto_repair: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None, index=True)
    requested_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    problem: Mapped[Problem] = relationship()


class StatementIntegrityFinding(Base):
    __tablename__ = "statement_integrity_findings"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[Optional[int]] = mapped_column(ForeignKey("statement_validation_jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    field: Mapped[str] = mapped_column(String(32), default="statement_md")  # statement_md | statement_md_en | editorial_md
    status: Mapped[str] = mapped_column(String(16), default="NEEDS_REVIEW", index=True)  # VERIFIED | REPAIRED | NEEDS_REVIEW | INVALID
    error_categories_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    issues_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    original_content: Mapped[str] = mapped_column(Text, default="")
    proposed_content: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    source_content_hash: Mapped[str] = mapped_column(String(64), default="")
    change_classification: Mapped[str] = mapped_column(String(24), default="presentation_only")  # presentation_only | semantic_risk
    repair_state: Mapped[str] = mapped_column(String(24), default="none", index=True)  # none | proposed | staged_contest | applied | dismissed | rolled_back
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    problem: Mapped[Problem] = relationship()


class StatementRepairRevision(Base):
    __tablename__ = "statement_repair_revisions"
    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[int] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), index=True)
    finding_id: Mapped[Optional[int]] = mapped_column(ForeignKey("statement_integrity_findings.id", ondelete="SET NULL"), nullable=True)
    field: Mapped[str] = mapped_column(String(32), default="statement_md")
    original_content: Mapped[str] = mapped_column(Text, default="")
    repaired_content: Mapped[str] = mapped_column(Text, default="")
    change_classification: Mapped[str] = mapped_column(String(24), default="presentation_only")
    applied_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    applied_automatically: Mapped[bool] = mapped_column(Boolean, default=False)
    rolled_back_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    rolled_back_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    problem: Mapped[Problem] = relationship()


# ==========================================
# AUTOMATED DATABASE BACKUP & DISASTER RECOVERY
# ==========================================
class BackupRecord(Base):
    __tablename__ = "backup_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    backup_uid: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    direction: Mapped[str] = mapped_column(String(24), index=True)  # sqlite_to_pb | pb_to_local
    source_engine: Mapped[str] = mapped_column(String(24), default="sqlite")  # sqlite | pocketbase
    backup_type: Mapped[str] = mapped_column(String(24), default="scheduled")  # scheduled | manual | pre_restore
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)  # pending | staged_local | uploaded | verified | failed | deleted
    schema_version: Mapped[str] = mapped_column(String(64), default="")
    db_change_fingerprint: Mapped[str] = mapped_column(String(64), default="", index=True)
    original_size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    compressed_size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    encrypted_size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256_plaintext: Mapped[str] = mapped_column(String(64), default="")
    sha256_encrypted: Mapped[str] = mapped_column(String(64), default="")
    encryption_meta_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    manifest_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    local_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    pb_record_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None, index=True)
    pb_file_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, default=None)
    pb_backup_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, default=None)
    secondary_location: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    verification_status: Mapped[str] = mapped_column(String(24), default="unverified", index=True)  # verified | failed | unverified
    verification_detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    integrity_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    fk_check_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    includes_external_assets: Mapped[bool] = mapped_column(Boolean, default=False)
    retention_tier: Mapped[str] = mapped_column(String(16), default="hourly")  # hourly | daily | weekly | pinned
    is_protected: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    uploaded_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)


class BackupJob(Base):
    __tablename__ = "backup_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    direction: Mapped[str] = mapped_column(String(24), index=True)  # sqlite_to_pb | pb_to_local | upload_staged | retention_cleanup
    trigger: Mapped[str] = mapped_column(String(24), default="scheduled")  # scheduled | manual | retry | pre_restore
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending | running | retry_wait | completed | failed | skipped
    dedupe_key: Mapped[str] = mapped_column(String(96), default="", index=True)
    backup_record_id: Mapped[Optional[int]] = mapped_column(ForeignKey("backup_records.id", ondelete="SET NULL"), nullable=True, default=None)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None, index=True)
    result_summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    requested_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)


class BackupAuditLog(Base):
    __tablename__ = "backup_audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    action: Mapped[str] = mapped_column(String(48), index=True)
    actor_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    actor_username: Mapped[str] = mapped_column(String(64), default="system")
    backup_uid: Mapped[Optional[str]] = mapped_column(String(80), nullable=True, default=None, index=True)
    status: Mapped[str] = mapped_column(String(24), default="ok")
    detail_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


# ==========================================
# PERSISTENT ADAPTIVE TEST GENERATION JOBS
# ==========================================
class TestGenerationJob(Base):
    __tablename__ = "test_generation_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[Optional[int]] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), nullable=True, index=True)
    dedupe_key: Mapped[str] = mapped_column(String(96), default="", index=True)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)  # pending | running | retry_wait | completed | incomplete | failed | staged_contest
    current_phase: Mapped[str] = mapped_column(String(32), default="queued")
    status_message: Mapped[str] = mapped_column(Text, default="")
    requested_count: Mapped[int] = mapped_column(Integer, default=40)
    explicit_override: Mapped[bool] = mapped_column(Boolean, default=False)
    preserve_existing_tests: Mapped[bool] = mapped_column(Boolean, default=False)
    generated_candidates_count: Mapped[int] = mapped_column(Integer, default=0)
    verified_count: Mapped[int] = mapped_column(Integer, default=0)
    rejected_count: Mapped[int] = mapped_column(Integer, default=0)
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0)
    remaining_count: Mapped[int] = mapped_column(Integer, default=40)
    batch_rounds_used: Mapped[int] = mapped_column(Integer, default=0)
    max_batch_rounds: Mapped[int] = mapped_column(Integer, default=12)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None, index=True)
    statement_md: Mapped[str] = mapped_column(Text, default="")
    custom_prompt: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    constraints_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    validator_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    reference_solution_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    brute_solution_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    generator_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    subtasks_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    staged_tests_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    seen_hashes_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    notes_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    brute_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    requested_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=None)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class VerifiedGeneratorRegistry(Base):
    """Persistent, versioned registry of verified problem generators & specs."""
    __tablename__ = "verified_generator_registry"

    id: Mapped[int] = mapped_column(primary_key=True)
    statement_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    constraints_hash: Mapped[str] = mapped_column(String(64), index=True)
    policy_version: Mapped[str] = mapped_column(String(32), default="v3.0")
    version: Mapped[int] = mapped_column(Integer, default=1)
    provenance: Mapped[str] = mapped_column(String(64), default="ai_verified")
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    constraints_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    generator_code: Mapped[str] = mapped_column(Text)
    validator_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    reference_solution_code: Mapped[str] = mapped_column(Text)
    brute_solution_code: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    brute_domain_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    verified_seeds_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    coverage_metadata_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    verification_evidence_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)




