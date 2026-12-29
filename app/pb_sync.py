from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import event, text
from sqlalchemy.orm import Session

from .models import (
    Comment,
    Contest,
    ContestParticipant,
    ContestProblem,
    Exam,
    ExamProblem,
    Notification,
    Problem,
    Submission,
    TestCase,
    User,
)
from .pb_client import PocketBaseClient

_pb_executor = ThreadPoolExecutor(max_workers=1)

MODEL_TO_COLLECTION = {
    User: "lvtoj_users",
    Problem: "lvtoj_problems",
    TestCase: "lvtoj_test_cases",
    Exam: "lvtoj_exams",
    ExamProblem: "lvtoj_exam_problems",
    Contest: "lvtoj_contests",
    ContestProblem: "lvtoj_contest_problems",
    ContestParticipant: "lvtoj_contest_participants",
    Submission: "lvtoj_submissions",
    Comment: "lvtoj_comments",
    Notification: "lvtoj_notifications",
}


def _dt_str(v: Optional[datetime]) -> str:
    return v.isoformat() if v else ""


def _parse_dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", ""))
    except Exception:
        return None


def serialize_model(obj: Any) -> Dict[str, Any]:
    if isinstance(obj, User):
        return {
            "username": obj.username,
            "display_name": obj.display_name or "",
            "pending_username": obj.pending_username or "",
            "password_hash": obj.password_hash,
            "role": obj.role,
            "team_role": getattr(obj, "team_role", "Khác") or "Khác",
            "is_approved": bool(getattr(obj, "is_approved", True)),
            "is_banned": bool(obj.is_banned),
            "locked_until": _dt_str(getattr(obj, "locked_until", None)),
            "about_me": getattr(obj, "about_me", "") or "",
            "avatar_url": getattr(obj, "avatar_url", None) or "",
            "pending_avatar_url": getattr(obj, "pending_avatar_url", None) or "",
            "must_change_password": bool(getattr(obj, "must_change_password", False)),
            "google_sub": getattr(obj, "google_sub", None) or "",
            "google_email": getattr(obj, "google_email", None) or "",
            "created_at": _dt_str(obj.created_at),
        }
    if isinstance(obj, Problem):
        return {
            "code": obj.code,
            "title": obj.title,
            "title_en": getattr(obj, "title_en", None) or "",
            "statement_md": obj.statement_md or "",
            "statement_md_en": getattr(obj, "statement_md_en", None) or "",
            "difficulty": obj.difficulty or "easy",
            "tags": obj.tags or "",
            "category": obj.category or "HSG THPT",
            "year": obj.year or 2026,
            "points": float(obj.points or 100.0),
            "is_public": bool(obj.is_public),
            "allowed_role": obj.allowed_role or "",
            "time_limit_ms": int(obj.time_limit_ms or 1000),
            "memory_limit_mb": int(obj.memory_limit_mb or 1024),
            "io_filename": obj.io_filename or "",
            "sample_input": obj.sample_input or "",
            "sample_output": obj.sample_output or "",
            "subtask_config": getattr(obj, "subtask_config", None) or "",
            "created_at": _dt_str(obj.created_at),
        }
    if isinstance(obj, TestCase):
        return {
            "problem_id": int(obj.problem_id),
            "input_data": obj.input_data or "",
            "expected_output": obj.expected_output or "",
            "is_sample": bool(obj.is_sample),
            "order_index": int(obj.order_index or 0),
            "subtask": int(obj.subtask) if getattr(obj, "subtask", None) is not None else None,
        }
    if isinstance(obj, Exam):
        return {
            "code": obj.code,
            "title": obj.title,
            "category": obj.category or "HSG THPT",
            "scope": obj.scope or "Toàn quốc",
            "organizer": obj.organizer or "",
            "year": int(obj.year or 2026),
            "exam_date": obj.exam_date or "",
            "description": obj.description or "",
            "is_public": bool(obj.is_public),
            "allowed_role": obj.allowed_role or "",
            "created_at": _dt_str(obj.created_at),
        }
    if isinstance(obj, ExamProblem):
        return {
            "exam_id": int(obj.exam_id),
            "problem_id": int(obj.problem_id),
            "points": float(obj.points or 10.0),
            "order_index": int(obj.order_index or 0),
        }
    if isinstance(obj, Contest):
        return {
            "code": obj.code,
            "title": obj.title,
            "description": obj.description or "",
            "start_time": _dt_str(obj.start_time),
            "end_time": _dt_str(obj.end_time),
            "password_hash": obj.password_hash or "",
            "is_public": bool(obj.is_public),
            "allowed_role": obj.allowed_role or "",
            "created_at": _dt_str(obj.created_at),
        }
    if isinstance(obj, ContestProblem):
        return {
            "contest_id": int(obj.contest_id),
            "problem_id": int(obj.problem_id),
            "points": float(obj.points or 100.0),
            "order_index": int(obj.order_index or 0),
        }
    if isinstance(obj, ContestParticipant):
        return {
            "contest_id": int(obj.contest_id),
            "user_id": int(obj.user_id),
            "joined_at": _dt_str(obj.joined_at),
        }
    if isinstance(obj, Submission):
        return {
            "user_id": int(obj.user_id),
            "problem_id": int(obj.problem_id),
            "contest_id": int(obj.contest_id) if obj.contest_id is not None else 0,
            "language": obj.language,
            "source_code": obj.source_code,
            "verdict": obj.verdict,
            "verdict_source": getattr(obj, "verdict_source", "client") or "client",
            "execution_time_ms": int(obj.execution_time_ms or 0),
            "passed_tests": int(obj.passed_tests or 0),
            "total_tests": int(obj.total_tests or 0),
            "created_at": _dt_str(obj.created_at),
        }
    if isinstance(obj, Comment):
        return {
            "problem_id": int(obj.problem_id),
            "user_id": int(obj.user_id),
            "content": obj.content,
            "is_approved": bool(getattr(obj, "is_approved", True)),
            "created_at": _dt_str(obj.created_at),
        }
    if isinstance(obj, Notification):
        return {
            "user_id": int(obj.user_id),
            "kind": getattr(obj, "kind", "info") or "info",
            "title": obj.title or "",
            "message": obj.message or "",
            "link": obj.link or "",
            "is_read": bool(obj.is_read),
            "created_at": _dt_str(obj.created_at),
        }
    return {}


def sync_from_pocketbase(SessionLocal) -> None:
    pb = PocketBaseClient()
    if not pb.enabled:
        return
    try:
        pb.ensure_collections()
        pb_users = pb.list_all("lvtoj_users")
        if not pb_users:
            return

        with SessionLocal() as db:
            # Safety guard: NEVER wipe local SQLite data if local DB already has problems/users
            # (prevents data loss when PocketBase was offline while records were created locally).
            local_prob_cnt = db.query(Problem).count()
            local_user_cnt = db.query(User).count()
            if local_prob_cnt > 0 or local_user_cnt > 0:
                print(
                    f"[PocketBase] Local SQL DB already hydrated ({local_user_cnt} users, {local_prob_cnt} problems); "
                    "skipping destructive full wipe on startup."
                )
                return

            # Hydrate empty local SQL DB from PocketBase
            dialect = db.bind.dialect.name if db.bind else ""
            if dialect == "sqlite":
                db.execute(text("PRAGMA foreign_keys=OFF"))
            elif dialect == "mysql":
                db.execute(text("SET FOREIGN_KEY_CHECKS=0"))
            for model_cls in (Notification, Comment, Submission, ContestParticipant, ContestProblem, ExamProblem, TestCase, Contest, Exam, Problem, User):
                db.query(model_cls).delete()

            for r in pb_users:
                db.add(User(
                    id=int(r["legacy_id"]),
                    username=r["username"],
                    display_name=r.get("display_name") or None,
                    pending_username=r.get("pending_username") or None,
                    password_hash=r["password_hash"],
                    role=r.get("role") or "student",
                    team_role=r.get("team_role") or "Khác",
                    is_approved=bool(r.get("is_approved", True)),
                    is_banned=bool(r.get("is_banned", False)),
                    locked_until=_parse_dt(r.get("locked_until")),
                    about_me=r.get("about_me") or "",
                    avatar_url=r.get("avatar_url") or None,
                    pending_avatar_url=r.get("pending_avatar_url") or None,
                    must_change_password=bool(r.get("must_change_password", False)),
                    google_sub=r.get("google_sub") or None,
                    google_email=r.get("google_email") or None,
                    created_at=_parse_dt(r.get("created_at")) or datetime.utcnow(),
                ))
            for r in pb.list_all("lvtoj_problems"):
                db.add(Problem(
                    id=int(r["legacy_id"]),
                    code=r["code"],
                    title=r["title"],
                    title_en=r.get("title_en") or None,
                    statement_md=r.get("statement_md") or "",
                    statement_md_en=r.get("statement_md_en") or None,
                    difficulty=r.get("difficulty") or "easy",
                    tags=r.get("tags") or "",
                    category=r.get("category") or "HSG THPT",
                    year=int(r["year"]) if r.get("year") else 2026,
                    points=float(r.get("points") or 100.0),
                    is_public=bool(r.get("is_public", True)),
                    allowed_role=r.get("allowed_role") or None,
                    time_limit_ms=int(r.get("time_limit_ms") or 1000),
                    memory_limit_mb=int(r.get("memory_limit_mb") or 1024),
                    io_filename=r.get("io_filename") or None,
                    sample_input=r.get("sample_input") or "",
                    sample_output=r.get("sample_output") or "",
                    subtask_config=r.get("subtask_config") or None,
                    created_at=_parse_dt(r.get("created_at")) or datetime.utcnow(),
                ))
            for r in pb.list_all("lvtoj_test_cases"):
                db.add(TestCase(
                    id=int(r["legacy_id"]),
                    problem_id=int(r["problem_id"]),
                    input_data=r.get("input_data") or "",
                    expected_output=r.get("expected_output") or "",
                    is_sample=bool(r.get("is_sample", False)),
                    order_index=int(r.get("order_index") or 0),
                    subtask=int(r["subtask"]) if r.get("subtask") is not None else None,
                ))
            for r in pb.list_all("lvtoj_exams"):
                db.add(Exam(
                    id=int(r["legacy_id"]),
                    code=r["code"],
                    title=r["title"],
                    category=r.get("category") or "HSG THPT",
                    scope=r.get("scope") or "Toàn quốc",
                    organizer=r.get("organizer") or "",
                    year=int(r.get("year") or 2026),
                    exam_date=r.get("exam_date") or None,
                    description=r.get("description") or "",
                    is_public=bool(r.get("is_public", True)),
                    allowed_role=r.get("allowed_role") or None,
                    created_at=_parse_dt(r.get("created_at")) or datetime.utcnow(),
                ))
            for r in pb.list_all("lvtoj_exam_problems"):
                db.add(ExamProblem(
                    id=int(r["legacy_id"]),
                    exam_id=int(r["exam_id"]),
                    problem_id=int(r["problem_id"]),
                    points=float(r.get("points") or 10.0),
                    order_index=int(r.get("order_index") or 0),
                ))
            for r in pb.list_all("lvtoj_contests"):
                db.add(Contest(
                    id=int(r["legacy_id"]),
                    code=r["code"],
                    title=r["title"],
                    description=r.get("description") or "",
                    start_time=_parse_dt(r.get("start_time")) or datetime.utcnow(),
                    end_time=_parse_dt(r.get("end_time")) or datetime.utcnow(),
                    password_hash=r.get("password_hash") or None,
                    is_public=bool(r.get("is_public", True)),
                    allowed_role=r.get("allowed_role") or None,
                    created_at=_parse_dt(r.get("created_at")) or datetime.utcnow(),
                ))
            for r in pb.list_all("lvtoj_contest_problems"):
                db.add(ContestProblem(
                    id=int(r["legacy_id"]),
                    contest_id=int(r["contest_id"]),
                    problem_id=int(r["problem_id"]),
                    points=float(r.get("points") or 100.0),
                    order_index=int(r.get("order_index") or 0),
                ))
            for r in pb.list_all("lvtoj_contest_participants"):
                db.add(ContestParticipant(
                    id=int(r["legacy_id"]),
                    contest_id=int(r["contest_id"]),
                    user_id=int(r["user_id"]),
                    joined_at=_parse_dt(r.get("joined_at")) or datetime.utcnow(),
                ))
            for r in pb.list_all("lvtoj_submissions"):
                cid = r.get("contest_id")
                db.add(Submission(
                    id=int(r["legacy_id"]),
                    user_id=int(r["user_id"]),
                    problem_id=int(r["problem_id"]),
                    contest_id=int(cid) if cid else None,
                    language=r.get("language") or "cpp17",
                    source_code=r.get("source_code") or "",
                    verdict=r.get("verdict") or "WA",
                    verdict_source=r.get("verdict_source") or "client",
                    execution_time_ms=int(r.get("execution_time_ms") or 0),
                    passed_tests=int(r.get("passed_tests") or 0),
                    total_tests=int(r.get("total_tests") or 0),
                    created_at=_parse_dt(r.get("created_at")) or datetime.utcnow(),
                ))
            for r in pb.list_all("lvtoj_comments"):
                db.add(Comment(
                    id=int(r["legacy_id"]),
                    problem_id=int(r["problem_id"]),
                    user_id=int(r["user_id"]),
                    content=r.get("content") or "",
                    is_approved=bool(r.get("is_approved", True)),
                    created_at=_parse_dt(r.get("created_at")) or datetime.utcnow(),
                ))
            for r in pb.list_all("lvtoj_notifications"):
                db.add(Notification(
                    id=int(r["legacy_id"]),
                    user_id=int(r["user_id"]),
                    kind=r.get("kind") or "info",
                    title=r.get("title") or "",
                    message=r.get("message") or "",
                    link=r.get("link") or None,
                    is_read=bool(r.get("is_read", False)),
                    created_at=_parse_dt(r.get("created_at")) or datetime.utcnow(),
                ))
            db.flush()

            # Ensure all problems have subtasks parsed and tests assigned
            try:
                from .subtask_service import compute_subtask_assignments, parse_subtasks_from_statement
                import json
                for p in db.query(Problem).all():
                    subs = None
                    if p.subtask_config:
                        try:
                            subs = json.loads(p.subtask_config)
                        except Exception:
                            pass
                    if not subs and p.statement_md:
                        subs = parse_subtasks_from_statement(p.statement_md)
                        if subs:
                            p.subtask_config = json.dumps(subs, ensure_ascii=False)
                    if subs:
                        tcs = db.query(TestCase).filter(TestCase.problem_id == p.id).order_by(TestCase.order_index.asc(), TestCase.id.asc()).all()
                        if tcs and any(tc.subtask is None for tc in tcs):
                            assigns = compute_subtask_assignments(len(tcs), subs)
                            for idx, tc in enumerate(tcs):
                                if tc.subtask is None:
                                    tc.subtask = assigns[idx] if idx < len(assigns) else int(subs[-1].get("id", len(subs)))
            except Exception as e_sub:
                print(f"[PocketBase sync subtasks note] {e_sub}")

            db.commit()
            db.execute(text("PRAGMA foreign_keys=ON"))
            print(f"[PocketBase] Synced {len(pb_users)} users from {pb.base_url}")
    except Exception as e:
        print(f"[PocketBase sync warning] {e}")


def attach_pb_listeners(SessionLocal) -> None:
    pb = PocketBaseClient()
    if not pb.enabled:
        return

    @event.listens_for(Session, "before_flush")
    def _capture_changes(session: Session, flush_context, instances):
        ops: List[Tuple[str, str, Any]] = session.info.setdefault("_pb_ops", [])
        for obj in session.new:
            col = MODEL_TO_COLLECTION.get(type(obj))
            if col:
                ops.append(("upsert_obj", col, obj))
        for obj in session.dirty:
            if session.is_modified(obj, include_collections=False):
                col = MODEL_TO_COLLECTION.get(type(obj))
                if col:
                    ops.append(("upsert_obj", col, obj))
        for obj in session.deleted:
            col = MODEL_TO_COLLECTION.get(type(obj))
            if col and getattr(obj, "id", None) is not None:
                ops.append(("delete", col, int(obj.id)))

    @event.listens_for(Session, "after_commit")
    def _push_changes(session: Session):
        ops = session.info.pop("_pb_ops", [])
        if not ops:
            return
        prepared: List[Tuple[str, str, int, Optional[dict]]] = []
        for kind, col, target in ops:
            if kind == "delete":
                prepared.append(("delete", col, target, None))
            elif getattr(target, "id", None) is not None:
                prepared.append(("upsert", col, int(target.id), serialize_model(target)))

        def _worker():
            client = PocketBaseClient()
            for kind, col, lid, payload in prepared:
                try:
                    if kind == "delete":
                        client.delete_by_legacy_id(col, lid)
                    else:
                        client.upsert_by_legacy_id(col, lid, payload)
                except Exception as exc:
                    print(f"[PocketBase write-through error] {kind} {col}#{lid}: {exc}")

        _pb_executor.submit(_worker)

    @event.listens_for(Session, "after_rollback")
    def _clear_changes(session: Session):
        session.info.pop("_pb_ops", None)
