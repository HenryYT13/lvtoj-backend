from datetime import datetime
from typing import Dict, List, Optional, Union

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from .. import config
from ..auth import get_current_user, get_optional_user, has_role_access, hash_password, require_admin, verify_password
from ..database import get_db
from ..discord_notify import format_user_label, notify_discord
from ..models import (
    Contest,
    ContestClarification,
    ContestParticipant,
    ContestProblem,
    ContestViolation,
    Problem,
    Submission,
    User,
    VirtualContestSession,
)
from ..notify_service import push_notification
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
    if user and user.role != "admin" and _status(c.start_time, c.end_time) == "active":
        locked_v = db.scalar(
            select(ContestViolation.id).where(
                ContestViolation.contest_id == c.id,
                ContestViolation.user_id == user.id,
                ContestViolation.is_unlocked == False,
            )
        )
        if locked_v:
            raise HTTPException(403, "Bạn đã bị khóa khỏi kỳ thi này do vi phạm quy chế. Vui lòng chờ Admin mở khóa.")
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
    if user.role != "admin" and _status(c.start_time, c.end_time) == "active":
        locked_v = db.scalar(
            select(ContestViolation.id).where(
                ContestViolation.contest_id == c.id,
                ContestViolation.user_id == user.id,
                ContestViolation.is_unlocked == False,
            )
        )
        if locked_v:
            raise HTTPException(403, "Bạn đã bị khóa khỏi kỳ thi này do vi phạm quy chế. Vui lòng chờ Admin mở khóa.")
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
            from ..judge_pool import has_active_judge_configured
            if has_active_judge_configured(db):
                try:
                    import json as _json
                    from .submissions import _call_docker_judge
                    from ..subtask_service import evaluate_subtasks

                    res = _call_docker_judge(p, language, source_code, db=db)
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
    from ..judge_pool import has_active_judge_configured
    from .submissions import start_rejudge_batch

    if not has_active_judge_configured(db):
        raise HTTPException(501, "Máy chủ chấm bài chưa được cấu hình.")
    c = _get_contest(db, cid)
    sub_ids = list(db.scalars(select(Submission.id).where(Submission.contest_id == c.id).order_by(Submission.id.asc())).all())
    if sub_ids:
        start_rejudge_batch(sub_ids)
    return {"status": "started", "total": len(sub_ids)}


@router.get("/{cid}/clarifications")
def list_clarifications(
    cid: int,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    c = _get_contest(db, cid)
    stmt = (
        select(ContestClarification)
        .options(joinedload(ContestClarification.user), joinedload(ContestClarification.problem))
        .where(ContestClarification.contest_id == c.id)
    )
    if not user:
        stmt = stmt.where(ContestClarification.is_public == True)
    elif user.role != "admin":
        stmt = stmt.where(or_(ContestClarification.is_public == True, ContestClarification.user_id == user.id))

    rows = db.scalars(stmt.order_by(ContestClarification.created_at.desc())).all()
    return [
        {
            "id": r.id,
            "problem_id": r.problem_id,
            "problem_code": r.problem.code if r.problem else None,
            "user_id": r.user_id,
            "username": r.user.username if r.user else "?",
            "question": r.question,
            "answer": r.answer,
            "is_public": r.is_public,
            "created_at": r.created_at,
            "answered_at": r.answered_at,
        }
        for r in rows
    ]


@router.post("/{cid}/clarifications", status_code=201)
def create_clarification(
    cid: int,
    body: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    c = _get_contest(db, cid)
    question = str((body or {}).get("question") or "").strip()
    if not question:
        raise HTTPException(400, "Nội dung câu hỏi không được để trống")
    pid = (body or {}).get("problem_id")
    clar = ContestClarification(
        contest_id=c.id,
        problem_id=int(pid) if pid else None,
        user_id=user.id,
        question=question[:2000],
        is_public=False,
    )
    db.add(clar)
    db.commit()
    db.refresh(clar)
    notify_discord(
        f"❓ Câu hỏi làm rõ đề — {c.title}",
        description=question[:1000],
        color=0xF59E0B,
        fields=[{"name": "Thí sinh", "value": format_user_label(user)}],
    )
    return {"id": clar.id, "status": "ok"}


@router.post("/{cid}/clarifications/{clar_id}/answer")
def answer_clarification(
    cid: int,
    clar_id: int,
    body: dict,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    c = _get_contest(db, cid)
    clar = db.get(ContestClarification, clar_id)
    if not clar or clar.contest_id != c.id:
        raise HTTPException(404, "Không tìm thấy câu hỏi")
    answer = str((body or {}).get("answer") or "").strip()
    if not answer:
        raise HTTPException(400, "Nội dung trả lời không được để trống")
    clar.answer = answer[:2000]
    clar.is_public = bool((body or {}).get("is_public", clar.is_public))
    clar.answered_at = datetime.utcnow()
    db.commit()
    push_notification(
        db,
        clar.user_id,
        f"❓ Ban tổ chức đã trả lời câu hỏi ({c.title})",
        answer[:200],
        kind="contest",
        link=f"/contests/{c.id}?tab=clarifications",
    )
    return {"status": "ok"}


@router.post("/{cid}/announcements", status_code=201)
def create_announcement(
    cid: int,
    body: dict,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    c = _get_contest(db, cid)
    msg = str((body or {}).get("message") or "").strip()
    if not msg:
        raise HTTPException(400, "Nội dung thông báo không được để trống")
    pid = (body or {}).get("problem_id")
    clar = ContestClarification(
        contest_id=c.id,
        problem_id=int(pid) if pid else None,
        user_id=user.id,
        question="📢 Thông báo từ Ban tổ chức",
        answer=msg[:2000],
        is_public=True,
        answered_at=datetime.utcnow(),
    )
    db.add(clar)
    db.commit()
    # Notify all participants
    pts = db.scalars(select(ContestParticipant.user_id).where(ContestParticipant.contest_id == c.id)).all()
    for uid in pts:
        push_notification(
            db,
            uid,
            f"📢 Thông báo kỳ thi: {c.title}",
            msg[:200],
            kind="contest",
            link=f"/contests/{c.id}?tab=clarifications",
        )
    return {"status": "ok"}


@router.get("/{cid}/virtual")
def get_virtual_status(
    cid: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    c = _get_contest(db, cid)
    sess = db.scalar(
        select(VirtualContestSession).where(
            VirtualContestSession.contest_id == c.id,
            VirtualContestSession.user_id == user.id,
        )
    )
    if not sess:
        return {"active": False, "session": None}
    now = datetime.utcnow()
    is_active = sess.started_at <= now <= sess.ends_at
    # Compute virtual user's score during [started_at, ends_at]
    subs = db.scalars(
        select(Submission)
        .options(joinedload(Submission.problem))
        .where(
            Submission.contest_id == c.id,
            Submission.user_id == user.id,
            Submission.created_at >= sess.started_at,
            Submission.created_at <= sess.ends_at,
        )
    ).all()
    prob_best = {}
    cp_points = {cp.problem_id: float(cp.points) for cp in c.problems}
    for s in subs:
        max_pts = cp_points.get(s.problem_id, 100.0)
        if getattr(s, "score", None) is not None:
            prob_max = float(getattr(s.problem, "points", 100.0) or 100.0)
            pts = (float(s.score) / prob_max) * max_pts if prob_max > 0 else 0.0
        else:
            pts = (s.passed_tests / s.total_tests) * max_pts if s.total_tests > 0 else 0.0
        prob_best[s.problem_id] = max(prob_best.get(s.problem_id, 0.0), round(pts, 1))
    return {
        "active": is_active,
        "session": {
            "id": sess.id,
            "started_at": sess.started_at,
            "ends_at": sess.ends_at,
            "virtual_score": round(sum(prob_best.values()), 1),
        },
    }


@router.post("/{cid}/virtual/start")
def start_virtual_contest(
    cid: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    c = _get_contest(db, cid)
    if _status(c.start_time, c.end_time) != "ended":
        raise HTTPException(400, "Chỉ có thể thi thử (Virtual Contest) sau khi kỳ thi đã kết thúc.")
    duration = c.end_time - c.start_time
    now = datetime.utcnow()
    sess = db.scalar(
        select(VirtualContestSession).where(
            VirtualContestSession.contest_id == c.id,
            VirtualContestSession.user_id == user.id,
        )
    )
    if sess:
        sess.started_at = now
        sess.ends_at = now + duration
    else:
        sess = VirtualContestSession(
            contest_id=c.id,
            user_id=user.id,
            started_at=now,
            ends_at=now + duration,
        )
        db.add(sess)
    db.commit()
    db.refresh(sess)
    return {"active": True, "started_at": sess.started_at, "ends_at": sess.ends_at}


@router.post("/{cid}/virtual/stop")
def stop_virtual_contest(
    cid: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    sess = db.scalar(
        select(VirtualContestSession).where(
            VirtualContestSession.contest_id == cid,
            VirtualContestSession.user_id == user.id,
        )
    )
    if sess:
        sess.ends_at = datetime.utcnow()
        db.commit()
    return {"active": False}


@router.get("/{cid}/export")
def export_contest_scores(
    cid: int,
    format: str = Query("xlsx", pattern="^(xlsx|csv)$"),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Export contest scores to Excel (.xlsx with 1 sheet per problem) or CSV (UTF-8 BOM)."""
    import csv
    import io
    import json as _json
    import re as _re

    c = _get_contest(db, cid)
    problems = list(c.problems)

    subs = db.scalars(
        select(Submission)
        .options(joinedload(Submission.user), joinedload(Submission.problem))
        .where(Submission.contest_id == c.id)
        .order_by(Submission.created_at.asc())
    ).all()

    participants = db.scalars(
        select(ContestParticipant).options(joinedload(ContestParticipant.user)).where(ContestParticipant.contest_id == c.id)
    ).all()

    users_map = {}
    for pt in participants:
        if pt.user:
            users_map[pt.user_id] = pt.user
    for s in subs:
        if s.user:
            users_map[s.user_id] = s.user

    # Track best submission & attempt count per (user_id, problem_id)
    best_sub = {}
    attempts = {}
    cp_points = {cp.problem_id: float(cp.points) for cp in problems}

    for s in subs:
        key = (s.user_id, s.problem_id)
        attempts[key] = attempts.get(key, 0) + 1
        max_pts = cp_points.get(s.problem_id, 100.0)
        if getattr(s, "score", None) is not None:
            prob_max = float(getattr(s.problem, "points", 100.0) or 100.0)
            pts = (float(s.score) / prob_max) * max_pts if prob_max > 0 else 0.0
        else:
            pts = (s.passed_tests / s.total_tests) * max_pts if s.total_tests > 0 else 0.0
        pts = round(pts, 2)

        prev = best_sub.get(key)
        if prev is None or (pts, s.passed_tests) > (prev["pts"], prev["sub"].passed_tests):
            best_sub[key] = {"pts": pts, "sub": s}

    def _subtask_text(s: Optional[Submission]) -> str:
        if not s or not getattr(s, "subtask_results", None):
            return ""
        try:
            arr = _json.loads(s.subtask_results)
            return "; ".join(
                f"{st.get('name', 'S')}: {st.get('passed', 0)}/{st.get('total', 0)} ({st.get('earned_points', 0)}đ)"
                for st in arr
            )
        except Exception:
            return ""

    safe_code = _re.sub(r"[^A-Za-z0-9_-]", "_", c.code or f"contest_{c.id}")

    if format == "csv":
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow([
            "STT Bài", "Mã bài", "Tên bài", "Username", "Họ và tên",
            "Điểm đạt", "Điểm tối đa", "Số test đúng", "Tổng số test",
            "Trạng thái", "Thời gian (ms)", "Số lần nộp", "Chi tiết Subtask",
        ])
        for p_idx, cp in enumerate(problems, 1):
            p = cp.problem
            tc_total = len(p.test_cases or [])
            rows_for_prob = []
            for uid, u in users_map.items():
                rec = best_sub.get((uid, p.id))
                s = rec["sub"] if rec else None
                pts = rec["pts"] if rec else 0.0
                passed = s.passed_tests if s else 0
                tot = s.total_tests if s and s.total_tests > 0 else tc_total
                rows_for_prob.append((
                    -pts, -passed, u.username.lower(),
                    [
                        p_idx, p.code, p.title, u.username, u.display_name or "",
                        pts, cp.points, passed, tot,
                        s.verdict if s else "Chưa nộp",
                        s.execution_time_ms if s else 0,
                        attempts.get((uid, p.id), 0),
                        _subtask_text(s),
                    ],
                ))
            rows_for_prob.sort(key=lambda x: (x[0], x[1], x[2]))
            for item in rows_for_prob:
                writer.writerow(item[3])

        return Response(
            content=buf.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{safe_code}-scores.csv"'},
        )

    # Excel (.xlsx) with Summary sheet + 1 sheet per problem
    import openpyxl
    from openpyxl.styles import Font

    wb = openpyxl.Workbook()
    ws_sum = wb.active
    ws_sum.title = "Tổng hợp"

    sum_headers = ["Hạng", "Username", "Họ và tên", "Số bài AC", "Tổng điểm"]
    for cp in problems:
        sum_headers.extend([f"{cp.problem.code} (Điểm)", f"{cp.problem.code} (Test đúng)"])
    ws_sum.append(sum_headers)
    for cell in ws_sum[1]:
        cell.font = Font(bold=True)

    summary_rows = []
    for uid, u in users_map.items():
        tot_pts = 0.0
        ac_cnt = 0
        per_prob_cols = []
        for cp in problems:
            p = cp.problem
            tc_total = len(p.test_cases or [])
            rec = best_sub.get((uid, p.id))
            s = rec["sub"] if rec else None
            pts = rec["pts"] if rec else 0.0
            tot_pts += pts
            if s and s.verdict == "AC":
                ac_cnt += 1
            passed = s.passed_tests if s else 0
            tot = s.total_tests if s and s.total_tests > 0 else tc_total
            per_prob_cols.extend([pts, f"{passed}/{tot}"])
        summary_rows.append((-round(tot_pts, 2), -ac_cnt, u.username.lower(), [u.username, u.display_name or "", ac_cnt, round(tot_pts, 2), *per_prob_cols]))

    summary_rows.sort(key=lambda x: (x[0], x[1], x[2]))
    for rank, item in enumerate(summary_rows, 1):
        ws_sum.append([rank, *item[3]])

    used_titles = {"Tổng hợp"}
    for p_idx, cp in enumerate(problems, 1):
        p = cp.problem
        raw_title = _re.sub(r"[:\\/?*\[\]]", "_", f"{p_idx}_{p.code}")[:31]
        sheet_title = raw_title
        suffix = 2
        while sheet_title in used_titles:
            sheet_title = f"{raw_title[:28]}_{suffix}"
            suffix += 1
        used_titles.add(sheet_title)

        ws = wb.create_sheet(title=sheet_title)
        ws.append([
            "STT", "Username", "Họ và tên", "Điểm đạt", "Điểm tối đa",
            "Số test đúng", "Tổng số test", "Kết quả", "Thời gian (ms)",
            "Số lần nộp", "Chi tiết Subtask",
        ])
        for cell in ws[1]:
            cell.font = Font(bold=True)

        tc_total = len(p.test_cases or [])
        prob_rows = []
        for uid, u in users_map.items():
            rec = best_sub.get((uid, p.id))
            s = rec["sub"] if rec else None
            pts = rec["pts"] if rec else 0.0
            passed = s.passed_tests if s else 0
            tot = s.total_tests if s and s.total_tests > 0 else tc_total
            prob_rows.append((
                -pts, -passed, u.username.lower(),
                [
                    u.username, u.display_name or "", pts, cp.points,
                    passed, tot, s.verdict if s else "Chưa nộp",
                    s.execution_time_ms if s else 0,
                    attempts.get((uid, p.id), 0),
                    _subtask_text(s),
                ],
            ))
        prob_rows.sort(key=lambda x: (x[0], x[1], x[2]))
        for idx, item in enumerate(prob_rows, 1):
            ws.append([idx, *item[3]])

    out_buf = io.BytesIO()
    wb.save(out_buf)
    out_buf.seek(0)
    return Response(
        content=out_buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe_code}-scores.xlsx"'},
    )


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
            "is_unlocked": bool(getattr(v, "is_unlocked", False)),
            "created_at": v.created_at,
        }
        for v in rows
    ]


@router.post("/{cid}/violations/{vid}/unlock")
def unlock_violator(
    cid: int,
    vid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    c = _get_contest(db, cid)
    v = db.get(ContestViolation, vid)
    if not v or v.contest_id != c.id:
        raise HTTPException(404, "Không tìm thấy bản ghi vi phạm")
    all_v = db.scalars(
        select(ContestViolation).where(
            ContestViolation.contest_id == c.id,
            ContestViolation.user_id == v.user_id,
        )
    ).all()
    for item in all_v:
        item.is_unlocked = True
    existing_pt = db.scalar(
        select(ContestParticipant).where(
            ContestParticipant.contest_id == c.id,
            ContestParticipant.user_id == v.user_id,
        )
    )
    if not existing_pt:
        db.add(ContestParticipant(contest_id=c.id, user_id=v.user_id))
    db.commit()
    push_notification(
        db,
        v.user_id,
        f"🔓 Đã mở khóa thi lại: {c.title}",
        "Quản trị viên đã mở khóa cho phép bạn tiếp tục tham gia kỳ thi.",
        kind="contest",
        link=f"/contests/{c.id}",
    )
    return {"status": "ok"}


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
