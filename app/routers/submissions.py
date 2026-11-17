from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from ..auth import (
    get_current_user,
    get_dt_lvt_locked_problem_ids,
    get_optional_user,
    has_role_access,
    require_admin,
    require_not_temp_locked,
)
from ..database import get_db
from ..models import Problem, Submission, User
from ..schemas import SubmissionCreate, SubmissionDetail, SubmissionOut
from .problems import _check_access

router = APIRouter(prefix="/api/submissions", tags=["submissions"])


SELF_REPORTED_NOTE = "Kết quả do trình duyệt tự báo, chưa được kiểm chứng trên máy chủ."


def _out(s: Submission, detail: bool = False):
    data = dict(
        id=s.id,
        user_id=s.user_id,
        username=s.user.username,
        problem_id=s.problem_id,
        problem_code=s.problem.code,
        problem_title=s.problem.title,
        contest_id=s.contest_id,
        language=s.language,
        verdict=s.verdict,
        verdict_source=getattr(s, "verdict_source", None) or "client",
        note=SELF_REPORTED_NOTE,
        execution_time_ms=s.execution_time_ms,
        passed_tests=s.passed_tests,
        total_tests=s.total_tests,
        created_at=s.created_at,
    )
    if detail:
        return SubmissionDetail(source_code=s.source_code, **data)
    return SubmissionOut(**data)


@router.post("", response_model=SubmissionOut, status_code=201)
def create_submission(
    body: SubmissionCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_not_temp_locked(user)
    p = db.get(Problem, body.problem_id)
    if not p:
        raise HTTPException(404, "Problem not found")
    _check_access(db, p, user, body.contest_id)
    if body.passed_tests > body.total_tests:
        raise HTTPException(400, "passed_tests > total_tests")

    payload = body.model_dump()
    payload.pop("verdict_source", None)
    s = Submission(user_id=user.id, verdict_source="client", **payload)
    db.add(s)
    db.commit()
    s.user, s.problem = user, p
    return _out(s)


@router.get("", response_model=List[SubmissionOut])
def list_submissions(
    user_id: Optional[int] = None,
    problem_id: Optional[int] = None,
    contest_id: Optional[int] = None,
    verdict: Optional[str] = None,
    language: Optional[str] = None,
    mine: bool = False,
    dt_lvt: bool = False,
    include_all: bool = False,
    since_id: Optional[int] = Query(None, description="Only return submissions with id > since_id (for live polling)"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current: Optional[User] = Depends(get_optional_user),
):
    locked_pids = get_dt_lvt_locked_problem_ids(db)
    if dt_lvt:
        if not has_role_access(current, "H/S đội tuyển LVT"):
            raise HTTPException(403, "Bạn cần có role 'H/S đội tuyển LVT' để xem các bài nộp này.")
        if not locked_pids:
            return []

    stmt = (
        select(Submission)
        .options(joinedload(Submission.user), joinedload(Submission.problem))
        .order_by(Submission.id.desc())
    )

    if dt_lvt:
        stmt = stmt.where(Submission.problem_id.in_(locked_pids))
    elif locked_pids and not (include_all and current and current.role == "admin"):
        stmt = stmt.where(Submission.problem_id.notin_(locked_pids))

    if mine:
        if not current:
            raise HTTPException(401, "Not authenticated")
        user_id = current.id

    if user_id:
        stmt = stmt.where(Submission.user_id == user_id)
    if problem_id:
        stmt = stmt.where(Submission.problem_id == problem_id)
    if contest_id:
        stmt = stmt.where(Submission.contest_id == contest_id)
    if verdict and verdict != "ALL":
        stmt = stmt.where(Submission.verdict == verdict)
    if language and language != "ALL":
        stmt = stmt.where(Submission.language == language)
    if since_id:
        stmt = stmt.where(Submission.id > since_id)

    return [_out(s) for s in db.scalars(stmt.offset(offset).limit(limit)).all()]


@router.get("/{sid}", response_model=SubmissionDetail)
def get_submission(
    sid: int,
    db: Session = Depends(get_db),
    current: Optional[User] = Depends(get_optional_user),
):
    s = db.get(Submission, sid)
    if not s:
        raise HTTPException(404, "Submission not found")
    locked_pids = get_dt_lvt_locked_problem_ids(db)
    if s.problem_id in locked_pids:
        if not current or (current.role != "admin" and current.id != s.user_id):
            raise HTTPException(403, "Chỉ Admin và người nộp bài mới có thể xem mã nguồn bài nộp ĐT LVT.")
    return _out(s, detail=True)


@router.delete("", status_code=204)
def delete_all_submissions(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    db.query(Submission).delete()
    db.commit()
    return Response(status_code=204)


@router.delete("/{sid}", status_code=204)
def delete_submission(
    sid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    s = db.get(Submission, sid)
    if not s:
        raise HTTPException(404, "Submission not found")
    db.delete(s)
    db.commit()
    return Response(status_code=204)
