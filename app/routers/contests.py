from datetime import datetime
from typing import Dict, List, Optional, Union

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from .. import config
from ..auth import get_current_user, get_optional_user, has_role_access, hash_password, require_admin, verify_password
from ..database import get_db
from ..discord_notify import format_user_label, notify_discord
from ..models import Contest, ContestParticipant, ContestProblem, ContestViolation, Problem, Submission, User
from ..schemas import (
    ContestCreate,
    ContestDetail,
    ContestListItem,
    ContestProblemAdd,
    ContestProblemItem,
    ContestProblemScore,
    ContestStandingsRow,
    ContestUnlockRequest,
    ContestUpdate,
)

router = APIRouter(prefix="/api/contests", tags=["contests"])


def _status(start: datetime, end: datetime) -> str:
    now = datetime.utcnow()
    if now < start:
        return "upcoming"
    if now > end:
        return "ended"
    return "active"


def _get_contest(db: Session, cid: int) -> Contest:
    c = db.get(Contest, cid)
    if not c:
        raise HTTPException(404, "Contest not found")
    return c


@router.get("", response_model=List[ContestListItem])
def list_contests(
    dt_lvt: bool = Query(False),
    include_all: bool = Query(False),
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    stmt = select(Contest).order_by(Contest.start_time.desc())
    if dt_lvt:
        if not has_role_access(user, "H/S đội tuyển LVT"):
            raise HTTPException(403, "Bạn cần có role 'H/S đội tuyển LVT' để truy cập mục này.")
        stmt = stmt.where(Contest.allowed_role == "H/S đội tuyển LVT")
        if not user or user.role != "admin":
            stmt = stmt.where(Contest.is_public == True)
    else:
        if not user or user.role != "admin":
            stmt = stmt.where(Contest.is_public == True)
        if not (include_all and user and user.role == "admin"):
            stmt = stmt.where(or_(Contest.allowed_role == None, Contest.allowed_role == ""))
    contests = db.scalars(stmt).all()

    joined_ids = set()
    if user:
        joined_ids = set(
            db.scalars(select(ContestParticipant.contest_id).where(ContestParticipant.user_id == user.id)).all()
        )

    out = []
    for c in contests:
        prob_count = len(c.problems)
        part_count = len(c.participants)
        out.append(
            ContestListItem(
                id=c.id,
                code=c.code,
                title=c.title,
                start_time=c.start_time,
                end_time=c.end_time,
                has_password=bool(c.password_hash),
                is_public=c.is_public,
                allowed_role=getattr(c, "allowed_role", None),
                problem_count=prob_count,
                participant_count=part_count,
                status=_status(c.start_time, c.end_time),
                is_joined=(user is not None and (c.id in joined_ids or user.role == "admin")),
            )
        )
    return out


def _to_detail(c: Contest, db: Session, user: Optional[User]) -> ContestDetail:
    status = _status(c.start_time, c.end_time)
    is_admin = user is not None and user.role == "admin"

    is_joined = False
    if user:
        if is_admin:
            is_joined = True
        else:
            is_joined = bool(
                db.scalar(
                    select(ContestParticipant).where(
                        ContestParticipant.contest_id == c.id,
                        ContestParticipant.user_id == user.id,
                    )
                )
            )

    has_pwd = bool(c.password_hash)
    can_view_problems = (not has_pwd or is_joined) and (status != "upcoming" or is_admin)

    prob_items: List[ContestProblemItem] = []
    if can_view_problems:
        user_scores = {}
        if user:
            subs = db.scalars(
                select(Submission).where(
                    Submission.user_id == user.id,
                    Submission.contest_id == c.id,
                )
            ).all()
            for s in subs:
                score = (s.passed_tests / s.total_tests) if s.total_tests > 0 else 0
                prev = user_scores.get(s.problem_id, (0, False, False))
                user_scores[s.problem_id] = (
                    max(prev[0], score),
                    prev[1] or s.verdict == "AC",
                    True,
                )

        for cp in c.problems:
            p = cp.problem
            ratio, is_ac, attempted = user_scores.get(p.id, (0, False, False))
            prob_items.append(
                ContestProblemItem(
                    id=cp.id,
                    problem_id=p.id,
                    code=p.code,
                    title=p.title,
                    points=cp.points,
                    order_index=cp.order_index,
                    solved=is_ac,
                    attempted=attempted,
                    user_score=round(ratio * cp.points, 1),
                )
            )

    return ContestDetail(
        id=c.id,
        code=c.code,
        title=c.title,
        description=c.description or "",
        start_time=c.start_time,
        end_time=c.end_time,
        has_password=has_pwd,
        is_public=c.is_public,
        allowed_role=getattr(c, "allowed_role", None),
        status=status,
        is_joined=is_joined,
        problems=prob_items,
    )


@router.get("/{cid}", response_model=ContestDetail)
def get_contest(
    cid: int,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    c = _get_contest(db, cid)
    c_role = getattr(c, "allowed_role", None)
    if c_role and not has_role_access(user, c_role):
        raise HTTPException(403, f"Kỳ thi này chỉ dành cho role '{c_role}'.")
    return _to_detail(c, db, user)


@router.post("/{cid}/unlock")
def unlock_contest(
    cid: int,
    body: ContestUnlockRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    c = _get_contest(db, cid)
    c_role = getattr(c, "allowed_role", None)
    if c_role and not has_role_access(user, c_role):
        raise HTTPException(403, f"Kỳ thi này chỉ dành cho role '{c_role}'.")
    if c.password_hash:
        if not verify_password(body.password, c.password_hash):
            raise HTTPException(400, "Mật khẩu không chính xác")

    # Add to participants if not already
    existing = db.scalar(
        select(ContestParticipant).where(
            ContestParticipant.contest_id == c.id,
            ContestParticipant.user_id == user.id,
        )
    )
    if not existing:
        db.add(ContestParticipant(contest_id=c.id, user_id=user.id))
        db.commit()
        notify_discord(
            f"🏆 Tham gia kỳ thi — {c.title}",
            color=0x10B981,
            fields=[{"name": "Người dùng", "value": format_user_label(user)}],
        )

    return {"status": "ok", "message": "Đã tham gia kỳ thi thành công"}


@router.post("/{cid}/leave")
def leave_contest(
    cid: int,
    reason: str = Query("Thoát toàn màn hình hoặc chuyển ứng dụng"),
    payload: Optional[dict] = Body(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    c = _get_contest(db, cid)
    body = payload or {}
    final_reason = str(body.get("reason") or reason or "Thoát toàn màn hình hoặc chuyển ứng dụng")[:250]
    problem_id = body.get("problem_id")
    language = body.get("language") or "cpp17"
    source_code = body.get("source_code") or ""

    sub_id: Optional[int] = None
    if problem_id and isinstance(source_code, str) and source_code.strip():
        p = db.get(Problem, int(problem_id))
        if p:
            verdict = "WA"
            v_source = "auto_kick"
            exec_ms = 0
            passed = 0
            total = len(p.test_cases or [])
            score_val = None
            subtask_json = None
            if config.JUDGE_SERVER_URL:
                try:
                    import json as _json
                    from .submissions import _call_docker_judge
                    from ..subtask_service import evaluate_subtasks

                    res = _call_docker_judge(p, language, source_code)
                    verdict = res.get("verdict", "RTE")
                    v_source = "server"
                    exec_ms = int(res.get("execution_time_ms", 0))
                    passed = int(res.get("passed_tests", 0))
                    total = int(res.get("total_tests", total))
                    test_results = res.get("test_results", []) or []
                    score_val, breakdown = evaluate_subtasks(p, list(p.test_cases or []), test_results)
                    if breakdown:
                        subtask_json = _json.dumps(breakdown, ensure_ascii=False)
                except Exception:
                    pass
            sub = Submission(
                user_id=user.id,
                problem_id=p.id,
                contest_id=c.id,
                language=language,
                source_code=source_code,
                verdict=verdict,
                verdict_source=v_source,
                execution_time_ms=exec_ms,
                passed_tests=passed,
                total_tests=total,
                score=score_val,
                subtask_results=subtask_json,
            )
            db.add(sub)
            db.flush()
            sub_id = sub.id

    violation = ContestViolation(
        contest_id=c.id,
        user_id=user.id,
        reason=final_reason,
        problem_id=int(problem_id) if problem_id else None,
        submission_id=sub_id,
        code_submitted=sub_id is not None,
    )
    db.add(violation)

    existing = db.scalar(
        select(ContestParticipant).where(
            ContestParticipant.contest_id == c.id,
            ContestParticipant.user_id == user.id,
        )
    )
    if existing:
        db.delete(existing)
    db.commit()

    fields = [
        {"name": "Người dùng", "value": format_user_label(user)},
        {"name": "Lý do", "value": final_reason[:200]},
    ]
    if sub_id is not None:
        fields.append({"name": "Nộp bài tự động", "value": f"Đã tự nộp bài đang dở (#{sub_id})"})

    notify_discord(
        f"🚨 Vi phạm & Thoát khỏi kỳ thi — {c.title}",
        color=0xEF4444,
        fields=fields,
    )
    return {"status": "ok", "message": "Đã thoát khỏi kỳ thi", "submission_id": sub_id}


@router.post("/{cid}/rejudge")
def rejudge_contest(
    cid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    from .submissions import start_rejudge_batch

    if not config.JUDGE_SERVER_URL:
        raise HTTPException(501, "Máy chủ chấm bài Docker (JUDGE_SERVER_URL) chưa được cấu hình.")
    c = _get_contest(db, cid)
    sub_ids = list(db.scalars(select(Submission.id).where(Submission.contest_id == c.id).order_by(Submission.id.asc())).all())
    if sub_ids:
        start_rejudge_batch(sub_ids)
    return {"status": "started", "total": len(sub_ids)}


@router.get("/{cid}/violations")
def list_contest_violations(
    cid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    _get_contest(db, cid)
    rows = db.scalars(
        select(ContestViolation)
        .options(joinedload(ContestViolation.user))
        .where(ContestViolation.contest_id == cid)
        .order_by(ContestViolation.created_at.desc())
    ).all()
    return [
        {
            "id": v.id,
            "user_id": v.user_id,
            "username": v.user.username if v.user else "?",
            "display_name": v.user.display_name if v.user else None,
            "reason": v.reason,
            "problem_id": v.problem_id,
            "submission_id": v.submission_id,
            "code_submitted": v.code_submitted,
            "created_at": v.created_at,
        }
        for v in rows
    ]


@router.get("/{cid}/standings", response_model=Union[List[ContestStandingsRow], dict])
def contest_standings(
    cid: int,
    db: Session = Depends(get_db),
    current: Optional[User] = Depends(get_optional_user),
):
    c = _get_contest(db, cid)
    if _status(c.start_time, c.end_time) == "active" and (not current or current.role != "admin"):
        raise HTTPException(403, "Bảng xếp hạng tạm ẩn trong thời gian thi.")
    if not config.RANKING_ENABLED:
        return {
            "enabled": False,
            "message": "Bảng xếp hạng tạm tắt vì kết quả chưa được chấm trên máy chủ.",
        }
    return _compute_contest_standings(cid, db)


def _compute_contest_standings(cid: int, db: Session) -> List[ContestStandingsRow]:
    c = _get_contest(db, cid)
    problems = c.problems
    prob_map = {cp.problem_id: (cp.problem.code, cp.points) for cp in problems}

    # Fetch all submissions for this contest
    subs = (
        db.scalars(
            select(Submission)
            .options(joinedload(Submission.user))
            .where(
                Submission.contest_id == c.id,
                Submission.created_at >= c.start_time,
                Submission.created_at <= c.end_time,
            )
            .order_by(Submission.created_at.asc())
        )
        .all()
    )

    # Also include all registered participants even if 0 submissions
    participants = db.scalars(
        select(ContestParticipant).options(joinedload(ContestParticipant.user)).where(ContestParticipant.contest_id == c.id)
    ).all()

    user_data: Dict[int, Dict] = {}
    for pt in participants:
        user_data[pt.user_id] = {
            "username": pt.user.username,
            "problem_scores": {
                cp.problem.code: ContestProblemScore(score=0.0, solved=False, attempts=0, time_minutes=0)
                for cp in problems
            },
            "total_score": 0.0,
            "total_time": 0,
        }

    for s in subs:
        if s.user_id not in user_data:
            user_data[s.user_id] = {
                "username": s.user.username,
                "problem_scores": {
                    cp.problem.code: ContestProblemScore(score=0.0, solved=False, attempts=0, time_minutes=0)
                    for cp in problems
                },
                "total_score": 0.0,
                "total_time": 0,
            }

        if s.problem_id not in prob_map:
            continue

        p_code, max_points = prob_map[s.problem_id]
        p_stat = user_data[s.user_id]["problem_scores"][p_code]

        # Calculate minutes from contest start
        mins = int((s.created_at - c.start_time).total_seconds() / 60)
        mins = max(0, mins)

        if not p_stat.solved:
            p_stat.attempts += 1
            if getattr(s, "score", None) is not None:
                prob_max = float(getattr(s.problem, "points", 100.0) or 100.0)
                pts = (float(s.score) / prob_max) * max_points if prob_max > 0 else 0
            else:
                pts = (s.passed_tests / s.total_tests) * max_points if s.total_tests > 0 else 0
            if pts > p_stat.score:
                p_stat.score = round(pts, 1)
            if s.verdict == "AC":
                p_stat.solved = True
                p_stat.score = max_points
                p_stat.time_minutes = mins

    # Calculate totals
    rows: List[ContestStandingsRow] = []
    for uid, data in user_data.items():
        total_score = sum(ps.score for ps in data["problem_scores"].values())
        # Total time is sum of minutes for solved problems + 20 min penalty per wrong attempt before AC
        total_time = 0
        for ps in data["problem_scores"].values():
            if ps.solved:
                total_time += ps.time_minutes + max(0, ps.attempts - 1) * 20

        data["total_score"] = round(total_score, 1)
        data["total_time"] = total_time
        rows.append(
            ContestStandingsRow(
                rank=1,
                user_id=uid,
                username=data["username"],
                total_score=data["total_score"],
                total_time=data["total_time"],
                problem_scores=data["problem_scores"],
            )
        )

    # Sort: highest score first, then lowest time
    rows.sort(key=lambda r: (-r.total_score, r.total_time, r.username.lower()))

    # Assign ranks
    prev_key = None
    rank = 0
    for idx, r in enumerate(rows, 1):
        key = (r.total_score, r.total_time)
        if key != prev_key:
            rank = idx
            prev_key = key
        r.rank = rank

    return rows


# ---------- Admin endpoints ----------
@router.post("", response_model=ContestDetail, status_code=201)
def create_contest(
    body: ContestCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    if db.scalar(select(Contest).where(Contest.code == body.code)):
        raise HTTPException(400, "Contest code already exists")
    if body.end_time <= body.start_time:
        raise HTTPException(400, "Thời gian kết thúc phải sau thời gian bắt đầu")

    pwd_hash = hash_password(body.password) if body.password else None
    c = Contest(
        code=body.code,
        title=body.title,
        description=body.description,
        start_time=body.start_time,
        end_time=body.end_time,
        password_hash=pwd_hash,
        is_public=body.is_public,
        allowed_role=(body.allowed_role or None),
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    return _to_detail(c, db, admin)


@router.put("/{cid}", response_model=ContestDetail)
def update_contest(
    cid: int,
    body: ContestUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    c = _get_contest(db, cid)
    data = body.model_dump(exclude_unset=True)

    if "code" in data and data["code"] != c.code:
        if db.scalar(select(Contest).where(Contest.code == data["code"])):
            raise HTTPException(400, "Contest code already exists")

    if "password" in data:
        pwd = data.pop("password")
        if pwd == "":
            c.password_hash = None
        elif pwd is not None:
            c.password_hash = hash_password(pwd)

    for k, v in data.items():
        setattr(c, k, v)

    if c.end_time <= c.start_time:
        raise HTTPException(400, "Thời gian kết thúc phải sau thời gian bắt đầu")

    db.commit()
    db.refresh(c)
    return _to_detail(c, db, admin)


@router.delete("/{cid}", status_code=204)
def delete_contest(
    cid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    c = _get_contest(db, cid)
    db.delete(c)
    db.commit()
    return Response(status_code=204)


@router.post("/{cid}/problems", status_code=201)
def add_problem_to_contest(
    cid: int,
    body: ContestProblemAdd,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    _get_contest(db, cid)
    p = db.get(Problem, body.problem_id)
    if not p:
        raise HTTPException(404, "Problem not found")

    existing = db.scalar(
        select(ContestProblem).where(
            ContestProblem.contest_id == cid,
            ContestProblem.problem_id == body.problem_id,
        )
    )
    if existing:
        existing.points = body.points
        existing.order_index = body.order_index
    else:
        cp = ContestProblem(
            contest_id=cid,
            problem_id=body.problem_id,
            points=body.points,
            order_index=body.order_index,
        )
        db.add(cp)
    db.commit()
    return {"status": "ok"}


@router.delete("/{cid}/problems/{pid}", status_code=204)
def remove_problem_from_contest(
    cid: int,
    pid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    cp = db.scalar(
        select(ContestProblem).where(
            ContestProblem.contest_id == cid,
            ContestProblem.problem_id == pid,
        )
    )
    if not cp:
        raise HTTPException(404, "Problem not in contest")
    db.delete(cp)
    db.commit()
    return Response(status_code=204)
