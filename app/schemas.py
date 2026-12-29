from datetime import datetime
import re
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

Verdict = Literal["AC", "WA", "TLE", "RTE", "CE", "MLE"]
Language = Literal[
    "cpp14",
    "cpp14_themis",
    "cpp17",
    "cpp17_themis",
    "cpp20",
    "cpp20_themis",
    "cpp26",
    "cpp26_themis",
    "python3",
]
TeamRole = Literal["H/S đội tuyển LVT", "Khác"]
AgeBand = Literal["under_16", "16_17", "18_plus", "unknown"]


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---- auth / users ----
class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=6, max_length=128)
    accepted_privacy: bool = False
    accepted_terms: Optional[bool] = None
    age_band: AgeBand = "unknown"
    guardian_acknowledged: bool = False
    privacy_version: str = Field(default="2026-12-06", max_length=32)
    terms_version: str = Field(default="2026-12-06", max_length=32)


class UserOut(ORM):
    id: int
    username: str
    display_name: Optional[str] = None
    pending_username: Optional[str] = None
    pending_display_name: Optional[str] = None
    role: str
    team_role: str = "Khác"
    is_approved: bool = True
    is_banned: bool = False
    locked_until: Optional[datetime] = None
    about_me: str = ""
    avatar_url: Optional[str] = None
    pending_avatar_url: Optional[str] = None
    must_change_password: bool = False
    google_email: Optional[str] = None
    two_factor_enabled: bool = False
    totp_enabled: bool = False
    zalo_2fa_enabled: bool = False
    zalo_chat_id_masked: Optional[str] = None
    age_band: str = "unknown"
    public_profile: bool = True
    privacy_policy_version: Optional[str] = None
    terms_version: Optional[str] = None
    guardian_acknowledged: bool = False
    processing_restricted: bool = False
    created_at: datetime


class UserUpdate(BaseModel):
    role: Optional[Literal["student", "admin", "banned"]] = None
    team_role: Optional[TeamRole] = None
    is_approved: Optional[bool] = None
    is_banned: Optional[bool] = None
    lock_hours: Optional[float] = Field(default=None, ge=0, le=8760)
    locked_until: Optional[datetime] = None
    about_me: Optional[str] = Field(default=None, max_length=15000)
    password: Optional[str] = Field(default=None, min_length=6, max_length=128)


class UserAboutUpdate(BaseModel):
    about_me: str = Field(default="", max_length=15000)


class UserAvatarUpdate(BaseModel):
    avatar_url: Optional[str] = Field(default=None, max_length=400000)


class UserProfileUpdate(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=64)
    new_username: Optional[str] = Field(default=None, min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    public_favourites: Optional[bool] = None


class ChangePasswordRequest(BaseModel):
    current_password: Optional[str] = Field(default=None, max_length=128)
    new_password: str = Field(min_length=6, max_length=128)


class GoogleCredentialRequest(BaseModel):
    credential: str = Field(min_length=10, max_length=8192)


class GoogleRegisterRequest(BaseModel):
    credential: str = Field(min_length=10, max_length=8192)
    username: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=6, max_length=128)
    accepted_privacy: bool = False
    accepted_terms: Optional[bool] = None
    age_band: AgeBand = "unknown"
    guardian_acknowledged: bool = False
    privacy_version: str = Field(default="2026-12-06", max_length=32)
    terms_version: str = Field(default="2026-12-06", max_length=32)


class UserPrivacyUpdate(BaseModel):
    age_band: Optional[AgeBand] = None
    public_profile: Optional[bool] = None
    public_favourites: Optional[bool] = None
    guardian_acknowledged: Optional[bool] = None
    processing_restricted: Optional[bool] = None


class ConsentRecordOut(ORM):
    id: int
    purpose: str
    policy_version: str
    granted: bool
    method: str
    age_band_at_time: str
    created_at: datetime


class PrivacyRequestCreate(BaseModel):
    request_type: Literal["export", "withdraw_consent", "stop_processing", "delete_account", "guardian_inquiry"]
    requester_role: Literal["user", "guardian"] = "user"
    guardian_contact: Optional[str] = Field(default=None, max_length=255)
    details: str = Field(default="", max_length=2000)


class PrivacyRequestOut(ORM):
    id: int
    user_id: Optional[int] = None
    username_snapshot: str
    request_type: str
    requester_role: str
    guardian_contact: Optional[str] = None
    details: str
    status: str
    admin_note: Optional[str] = None
    created_at: datetime
    resolved_at: Optional[datetime] = None


class PrivacyRequestAdminUpdate(BaseModel):
    status: Literal["pending", "in_progress", "completed", "rejected"]
    admin_note: Optional[str] = Field(default=None, max_length=2000)


class DeleteAccountRequest(BaseModel):
    password: Optional[str] = Field(default=None, max_length=128)
    confirm_username: str = Field(min_length=1, max_length=64)
    reason: Optional[str] = Field(default="", max_length=500)


class UserTempLockRequest(BaseModel):
    hours: float = Field(ge=0, le=8760)


class UserSolvedProblem(BaseModel):
    id: int
    code: str
    title: str
    difficulty: str
    is_public: Optional[bool] = False


class UserProfileOut(BaseModel):
    id: int
    username: str
    display_name: Optional[str] = None
    pending_username: Optional[str] = None
    pending_display_name: Optional[str] = None
    role: str
    team_role: str = "Khác"
    about_me: str = ""
    avatar_url: Optional[str] = None
    pending_avatar_url: Optional[str] = None
    created_at: datetime
    solved_count: int = 0
    total_submissions: int = 0
    ac_submissions: int = 0
    solved_problems: List[UserSolvedProblem] = []
    topic_stats: List[dict] = []
    difficulty_stats: dict = {}
    current_streak: int = 0
    longest_streak: int = 0
    activity_heatmap: List[dict] = []
    public_favourites: bool = False
    favourite_problems: List[UserSolvedProblem] = []
    badges: List[dict] = []


class UserPublicListItem(BaseModel):
    id: int
    username: str
    display_name: Optional[str] = None
    avatar_url: Optional[str] = None
    role: str
    team_role: str = "Khác"
    solved_count: int = 0
    total_submissions: int = 0
    created_at: datetime


class Token(BaseModel):
    access_token: Optional[str] = None
    token_type: str = "bearer"
    user: Optional[UserOut] = None
    two_factor_required: bool = False
    temp_token: Optional[str] = None
    methods: Optional[List[str]] = None
    zalo_chat_id_masked: Optional[str] = None


class RegisterResponse(BaseModel):
    pending: bool = True
    message: str
    user: UserOut


# ---- comments ----
class CommentCreate(BaseModel):
    content: str = Field(min_length=1, max_length=2000)


class CommentOut(ORM):
    id: int
    problem_id: int
    problem_code: Optional[str] = None
    problem_title: Optional[str] = None
    user_id: int
    username: str
    user_role: str
    content: str
    is_approved: bool = True
    created_at: datetime


# ---- test cases ----
class TestCaseBase(BaseModel):
    input_data: str = ""
    expected_output: str = ""
    is_sample: bool = False
    order_index: int = 0
    subtask: Optional[int] = None


class TestCaseCreate(TestCaseBase):
    pass


class TestCaseOut(ORM, TestCaseBase):
    id: int
    problem_id: int


# ---- problems ----
class ProblemBase(BaseModel):
    code: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    title: str = Field(min_length=1, max_length=200)
    title_en: Optional[str] = Field(default=None, max_length=200)
    statement_md: str = ""
    statement_md_en: Optional[str] = None
    difficulty: Literal["easy", "medium", "hard"] = "easy"
    tags: str = ""
    category: str = "HSG THPT"
    year: Optional[int] = Field(default=2026, ge=1990, le=2100)
    points: float = 100.0
    is_public: bool = True
    allowed_role: Optional[str] = None
    time_limit_ms: int = Field(default=1000, ge=100, le=20000)
    memory_limit_mb: int = Field(default=1024, ge=16, le=2048)
    io_filename: Optional[str] = Field(default=None, max_length=32, pattern=r"^[A-Za-z0-9_-]*$")
    sample_input: str = ""
    sample_output: str = ""
    subtask_config: Optional[str] = None
    editorial_md: Optional[str] = None
    ai_hint_enabled: bool = False
    publish_at: Optional[datetime] = None

    @field_validator("difficulty", mode="before")
    @classmethod
    def clean_difficulty(cls, v):
        if not v:
            return "easy"
        s = str(v).lower().strip()
        return s if s in ("easy", "medium", "hard") else "easy"

    @field_validator("io_filename", mode="before")
    @classmethod
    def clean_io_filename(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        if not s:
            return None
        # Remove extension like .inp, .out
        s = re.sub(r"\.(?:inp|out|in)$", "", s, flags=re.I).strip()
        # Remove all spaces and disallowed characters
        s = re.sub(r"[^A-Za-z0-9_-]", "", s)
        return s.upper() or None

    @field_validator("code", mode="before")
    @classmethod
    def clean_code(cls, v):
        if not v:
            return v
        s = str(v).strip().upper()
        s = re.sub(r"[^A-Za-z0-9_-]", "", s)
        return s


class ProblemCreate(ProblemBase):
    test_cases: List[TestCaseCreate] = []


class ProblemUpdate(BaseModel):
    code: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_-]+$")
    title: Optional[str] = None
    title_en: Optional[str] = None
    statement_md: Optional[str] = None
    statement_md_en: Optional[str] = None
    difficulty: Optional[Literal["easy", "medium", "hard"]] = None
    tags: Optional[str] = None
    category: Optional[str] = None
    year: Optional[int] = Field(default=None, ge=1990, le=2100)
    points: Optional[float] = None
    is_public: Optional[bool] = None
    allowed_role: Optional[str] = None
    time_limit_ms: Optional[int] = Field(default=None, ge=100, le=20000)
    memory_limit_mb: Optional[int] = Field(default=None, ge=16, le=2048)
    io_filename: Optional[str] = Field(default=None, max_length=32, pattern=r"^[A-Za-z0-9_-]*$")
    sample_input: Optional[str] = None
    sample_output: Optional[str] = None
    subtask_config: Optional[str] = None
    editorial_md: Optional[str] = None
    ai_hint_enabled: Optional[bool] = None
    publish_at: Optional[datetime] = None
    test_case_subtasks: Optional[List[dict]] = None  # [{"id": int, "subtask": Optional[int]}]

    @field_validator("difficulty", mode="before")
    @classmethod
    def clean_difficulty(cls, v):
        if not v:
            return "easy"
        s = str(v).lower().strip()
        return s if s in ("easy", "medium", "hard") else "easy"

    @field_validator("io_filename", mode="before")
    @classmethod
    def clean_io_filename(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        if not s:
            return None
        s = re.sub(r"\.(?:inp|out|in)$", "", s, flags=re.I).strip()
        s = re.sub(r"[^A-Za-z0-9_-]", "", s)
        return s.upper() or None

    @field_validator("code", mode="before")
    @classmethod
    def clean_code(cls, v):
        if v is None:
            return None
        s = str(v).strip().upper()
        s = re.sub(r"[^A-Za-z0-9_-]", "", s)
        return s or None


class ProblemListItem(ORM):
    id: int
    code: str
    title: str
    title_en: Optional[str] = None
    difficulty: str
    tags: str
    category: str = "HSG THPT"
    year: Optional[int] = 2026
    points: float = 100.0
    is_public: bool = True
    allowed_role: Optional[str] = None
    solved: bool = False
    attempted: bool = False
    solved_count: int = 0
    total_submissions: int = 0
    ac_rate: float = 0.0


class ProblemOut(ORM, ProblemBase):
    id: int
    created_at: datetime
    samples: List[TestCaseOut] = []
    editorial_locked: bool = False


# ---- contests ----
class ContestProblemItem(BaseModel):
    id: int
    problem_id: int
    code: str
    title: str
    points: float
    order_index: int
    solved: bool = False
    attempted: bool = False
    user_score: float = 0.0


class ContestListItem(ORM):
    id: int
    code: str
    title: str
    start_time: datetime
    end_time: datetime
    has_password: bool
    is_public: bool
    allowed_role: Optional[str] = None
    problem_count: int
    participant_count: int
    status: Literal["upcoming", "active", "ended"]
    is_joined: bool = False


class ContestDetail(ORM):
    id: int
    code: str
    title: str
    description: str
    start_time: datetime
    end_time: datetime
    has_password: bool
    is_public: bool
    allowed_role: Optional[str] = None
    status: Literal["upcoming", "active", "ended"]
    is_joined: bool
    problems: List[ContestProblemItem] = []


class ContestCreate(BaseModel):
    code: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    start_time: datetime
    end_time: datetime
    password: Optional[str] = None
    is_public: bool = True
    allowed_role: Optional[str] = None


class ContestUpdate(BaseModel):
    code: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_-]+$")
    title: Optional[str] = None
    description: Optional[str] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    password: Optional[str] = None  # None = keep unchanged, "" = remove password
    is_public: Optional[bool] = None
    allowed_role: Optional[str] = None


class ContestProblemAdd(BaseModel):
    problem_id: int
    points: float = 100.0
    order_index: int = 0


class ContestUnlockRequest(BaseModel):
    password: str


class ContestProblemScore(BaseModel):
    score: float = 0.0
    solved: bool = False
    attempts: int = 0
    time_minutes: int = 0


class ContestStandingsRow(BaseModel):
    rank: int
    user_id: int
    username: str
    total_score: float
    total_time: int
    problem_scores: Dict[str, ContestProblemScore] = {}



# ---- import helpers ----
class DirectoryScanRequest(BaseModel):
    path: str


class DirectoryImportRequest(BaseModel):
    path: str
    category: Optional[str] = "Chưa phân loại"
    is_public: Optional[bool] = True
    default_difficulty: Optional[str] = "easy"
    default_points: Optional[float] = 100.0


class BulkProblemCreateRequest(BaseModel):
    problems: List[ProblemCreate]

class SubmissionJudgeCreate(BaseModel):
    problem_id: int
    language: Language
    source_code: str = Field(max_length=65536)
    contest_id: Optional[int] = None


class SubmissionCreate(BaseModel):
    problem_id: int
    language: Language
    source_code: str = Field(max_length=65536)
    verdict: Verdict
    execution_time_ms: int = Field(ge=0)
    passed_tests: int = Field(ge=0)
    total_tests: int = Field(ge=0)
    contest_id: Optional[int] = None


class SubmissionOut(ORM):
    id: int
    user_id: int
    username: str
    problem_id: int
    problem_code: str
    problem_title: str
    contest_id: Optional[int] = None
    language: str
    verdict: str
    verdict_source: str = "client"
    note: str = "Kết quả do trình duyệt tự báo, chưa được kiểm chứng trên máy chủ."
    execution_time_ms: int
    passed_tests: int
    total_tests: int
    score: Optional[float] = None
    subtask_results: Optional[str] = None
    is_shared: bool = False
    created_at: datetime


class SubmissionDetail(SubmissionOut):
    source_code: str


class SubmissionJudgeOut(SubmissionOut):
    compile_output: str = ""
    test_results: List[dict] = []
    subtask_breakdown: List[dict] = []
    effective_memory_limit_mb: Optional[int] = None
    requested_memory_limit_mb: Optional[int] = None
    memory_capped: bool = False
    infrastructure_memory_cap_hit: bool = False


class LeaderboardRow(BaseModel):
    rank: int
    user_id: int
    username: str
    solved: int
    score: float
    submissions: int


# ---- AI Test Generator ----
class GenerateTestsRequest(BaseModel):
    statement_md: str
    count: Optional[int] = Field(default=None, ge=1, le=100)
    custom_prompt: Optional[str] = None
    api_key: Optional[str] = None
    problem_id: Optional[int] = None
    preserve_existing_tests: bool = False


class GeneratedTestCase(BaseModel):
    input_data: str
    expected_output: str
    is_sample: bool = False
    note: Optional[str] = None
    category: Optional[str] = None
    subtask: Optional[int] = None
    integrity_status: str = "UNVERIFIED"
    validation_detail: Optional[str] = None


class GenerateTestsResponse(BaseModel):
    status: str = "completed"  # completed | incomplete | failed
    job_id: Optional[int] = None
    requested_count: int = 40
    generated_candidates_count: int = 0
    verified_count: int = 0
    rejected_count: int = 0
    duplicate_count: int = 0
    remaining_count: int = 0
    can_resume: bool = False
    count: int
    tests: List[GeneratedTestCase]
    subtasks: List[dict] = []
    verification_status: str = "UNVERIFIED"
    requires_admin_review: bool = True
    brute_verified: bool = False
    reference_solution_code: Optional[str] = None
    brute_solution_code: Optional[str] = None
    validator_code: Optional[str] = None
    generator_code: Optional[str] = None
    constraints_json: Optional[str] = None
    verification_notes: List[str] = []


class CreateTestGenJobRequest(BaseModel):
    statement_md: str
    count: Optional[int] = Field(default=None, ge=1, le=100)
    custom_prompt: Optional[str] = None
    api_key: Optional[str] = None
    problem_id: Optional[int] = None
    preserve_existing_tests: bool = False
    synchronous: bool = False


class PublishTestGenJobRequest(BaseModel):
    approve_contest_changes: bool = False
    rejudge_affected: bool = True


# ==========================================
# EXAMS (Thư viện đề thi)
# ==========================================
class ExamProblemItem(BaseModel):
    problem_id: int
    code: str
    title: str
    points: float = 10.0
    order_index: int = 0
    user_score: float = 0.0
    user_progress: float = 0.0
    user_verdict: Optional[str] = None


class ExamListItem(BaseModel):
    id: int
    code: str
    title: str
    category: str
    scope: str
    organizer: str
    year: int
    exam_date: Optional[str] = None
    description: str = ""
    is_public: bool = True
    allowed_role: Optional[str] = None
    publish_at: Optional[datetime] = None
    problem_count: int = 0
    total_points: float = 0.0
    user_score: float = 0.0
    user_progress: float = 0.0
    created_at: datetime


class ExamDetail(BaseModel):
    id: int
    code: str
    title: str
    category: str
    scope: str
    organizer: str
    year: int
    exam_date: Optional[str] = None
    description: str = ""
    is_public: bool = True
    allowed_role: Optional[str] = None
    publish_at: Optional[datetime] = None
    total_points: float = 0.0
    user_score: float = 0.0
    user_progress: float = 0.0
    created_at: datetime
    problems: List[ExamProblemItem] = []


class ExamProblemInput(BaseModel):
    problem_id: int
    points: float = 10.0
    order_index: int = 0


class ExamCreate(BaseModel):
    code: str = Field(min_length=2, max_length=64)
    title: str = Field(min_length=2, max_length=255)
    category: str = Field(default="HSG THPT", max_length=64)
    scope: str = Field(default="Toàn quốc", max_length=64)
    organizer: str = Field(default="", max_length=128)
    year: int = Field(default=2026, ge=1990, le=2100)
    exam_date: Optional[str] = None
    description: Optional[str] = ""
    is_public: bool = True
    allowed_role: Optional[str] = None
    publish_at: Optional[datetime] = None
    problems: List[ExamProblemInput] = []


class ExamUpdate(BaseModel):
    code: Optional[str] = Field(default=None, min_length=2, max_length=64)
    title: Optional[str] = Field(default=None, min_length=2, max_length=255)
    category: Optional[str] = None
    scope: Optional[str] = None
    organizer: Optional[str] = None
    year: Optional[int] = Field(default=None, ge=1990, le=2100)
    exam_date: Optional[str] = None
    description: Optional[str] = None
    is_public: Optional[bool] = None
    allowed_role: Optional[str] = None
    publish_at: Optional[datetime] = None
    problems: Optional[List[ExamProblemInput]] = None


class ExamListResponse(BaseModel):
    items: List[ExamListItem]
    total: int
    page: int
    page_size: int
    total_pages: int


# ---- playground ----
class PlaygroundRunRequest(BaseModel):
    language: Language
    source_code: str = Field(min_length=1, max_length=100000)
    stdin: str = Field(default="", max_length=262144)
    filename: Optional[str] = Field(default=None, max_length=64)
    extra_files: Optional[Dict[str, str]] = None
    time_limit_ms: int = Field(default=2000, ge=200, le=5000)
    memory_limit_mb: int = Field(default=256, ge=64, le=512)


class PlaygroundRunOut(BaseModel):
    status: Literal["OK", "CE", "RE", "TLE", "MLE"]
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    compile_output: str = ""
    execution_time_ms: int = 0
    memory_kb: Optional[int] = None
    compiler_version: str = ""


# ---- Notifications ----
class NotificationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    kind: str
    title: str
    message: str
    link: Optional[str] = None
    is_read: bool
    created_at: datetime


class NotificationListOut(BaseModel):
    items: List[NotificationOut]
    unread_count: int


class NotificationBroadcastRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    message: str = Field(default="", max_length=2000)
    link: Optional[str] = Field(default=None, max_length=255)
    target_role: Optional[str] = None  # None = all approved users, or specific team_role/role
    target_user_id: Optional[int] = None


class PushSubscriptionIn(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2000)
    keys: dict


class TotpSetupResponse(BaseModel):
    secret: str
    otpauth_url: str
    qr_code_svg: str


class VerifyCodeRequest(BaseModel):
    code: str = Field(min_length=6, max_length=32)


class Disable2FARequest(BaseModel):
    password: Optional[str] = Field(default=None, max_length=128)
    code: Optional[str] = Field(default=None, max_length=32)


class ZaloSetupResponse(BaseModel):
    link_code: str
    bot_name: str
    bot_available: bool
    webhook_url: str


class ZaloDirectLinkRequest(BaseModel):
    chat_id: str = Field(min_length=3, max_length=64)


class VerifyLogin2FARequest(BaseModel):
    temp_token: str = Field(min_length=10)
    code: str = Field(min_length=6, max_length=32)


class ResendZaloOTPRequest(BaseModel):
    temp_token: str = Field(min_length=10)


class Login2FARequiredResponse(BaseModel):
    two_factor_required: bool = True
    temp_token: str
    methods: List[str]
    zalo_chat_id_masked: Optional[str] = None


# ---- Admin Judge & AI Settings ----
class JudgeSettingsUpdate(BaseModel):
    vps_judging_mode: bool


class AiSettingsUpdate(BaseModel):
    priority: Literal["groq_first", "deepseek_first", "groq_only", "deepseek_only"]


class AutoValidationSettingUpdate(BaseModel):
    auto_test_validation: bool


class ProblemIntegrityConfigUpdate(BaseModel):
    reference_solution_code: Optional[str] = None
    reference_solution_lang: Optional[Language] = None
    brute_solution_code: Optional[str] = None
    brute_solution_lang: Optional[Language] = None
    validator_code: Optional[str] = None
    constraints_json: Optional[str] = None
    checker_type: Optional[Literal["exact", "float", "special"]] = None
    checker_code: Optional[str] = None
    checker_tolerance: Optional[float] = Field(default=None, gt=0.0, le=1.0)


class ValidateProblemRequest(BaseModel):
    auto_repair: bool = False
    force: bool = False
    synchronous: bool = False


class ApplyRepairsRequest(BaseModel):
    finding_ids: Optional[List[int]] = None
    approve_contest_changes: bool = False
    rejudge_affected: bool = True


class RollbackRepairRequest(BaseModel):
    revision_id: Optional[int] = None
    rejudge_affected: bool = True


class AutoStatementValidationUpdate(BaseModel):
    auto_statement_validation: bool


class StatementCheckRequest(BaseModel):
    content: str = ""
    lang: Literal["vi", "en"] = "vi"


class ValidateStatementRequest(BaseModel):
    auto_repair: bool = False
    force: bool = False
    synchronous: bool = False


class ApplyStatementRepairsRequest(BaseModel):
    finding_ids: Optional[List[int]] = None
    approve_contest_changes: bool = False
    approve_semantic_changes: bool = False


class RollbackStatementRepairRequest(BaseModel):
    revision_id: Optional[int] = None


class ClientRenderErrorReport(BaseModel):
    field: Literal["statement_md", "statement_md_en", "editorial_md"] = "statement_md"
    message: str = Field(default="", max_length=400)


# ==========================================
# AUTOMATED DATABASE BACKUP & RECOVERY
# ==========================================
class BackupConfigUpdate(BaseModel):
    auto_backup_enabled: Optional[bool] = None
    sqlite_to_pb_enabled: Optional[bool] = None
    pb_to_local_enabled: Optional[bool] = None
    sqlite_interval_minutes: Optional[int] = Field(default=None, ge=1, le=1440)
    pb_interval_hours: Optional[int] = Field(default=None, ge=1, le=168)
    retain_hourly_hours: Optional[int] = Field(default=None, ge=1, le=168)
    retain_daily_days: Optional[int] = Field(default=None, ge=1, le=90)
    retain_weekly_weeks: Optional[int] = Field(default=None, ge=1, le=52)
    max_local_storage_mb: Optional[int] = Field(default=None, ge=50, le=50000)
    max_remote_storage_mb: Optional[int] = Field(default=None, ge=50, le=100000)
    min_free_disk_mb: Optional[int] = Field(default=None, ge=64, le=20000)
    secondary_backup_dir: Optional[str] = Field(default=None, max_length=500)


class BackupRunRequest(BaseModel):
    direction: Literal["sqlite_to_pb", "pb_to_local", "both", "upload_staged"] = "sqlite_to_pb"
    force: bool = True
    synchronous: bool = True


class ApplyBackupRestoreRequest(BaseModel):
    approve_production_restore: bool = False
    confirmation_code: str = ""





