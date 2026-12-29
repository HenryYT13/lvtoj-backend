from datetime import datetime
import json
import urllib.error
import urllib.request
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .. import config
from ..judge_pool import (
    begin_contestant_judge,
    call_judge_http,
    end_contestant_judge,
    get_active_judge_mode,
    get_judge_nodes,
    has_active_judge_configured,
    is_vps_judging_mode,
)
from ..auth import (
    get_current_user,
    get_dt_lvt_locked_problem_ids,
    get_optional_user,
    has_role_access,
    require_admin,
    require_not_temp_locked,
)
from ..database import get_db
from ..discord_notify import format_user_label, notify_discord
from ..models import Contest, ContestViolation, Problem, Submission, User
from ..notify_service import push_notification
from ..subtask_service import evaluate_subtasks
from ..badge_service import evaluate_and_award_badges
from ..schemas import (
    SubmissionCreate,
    SubmissionDetail,
    SubmissionJudgeCreate,
    SubmissionJudgeOut,
    SubmissionOut,
)
from .problems import _check_access

router = APIRouter(prefix="/api/submissions", tags=["submissions"])


SELF_REPORTED_NOTE = "Kết quả do trình duyệt tự báo, chưa được kiểm chứng trên máy chủ."
SERVER_JUDGED_NOTE = "Kết quả được chấm trực tiếp trên máy chủ (Docker Sandbox)."


def _out(s: Submission, detail: bool = False):
    v_source = getattr(s, "verdict_source", None) or "client"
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
        verdict_source=v_source,
        note=SERVER_JUDGED_NOTE if v_source == "server" else SELF_REPORTED_NOTE,
        execution_time_ms=s.execution_time_ms,
        passed_tests=s.passed_tests,
        total_tests=s.total_tests,
        score=getattr(s, "score", None),
        subtask_results=getattr(s, "subtask_results", None),
        is_shared=bool(getattr(s, "is_shared", False)),
        created_at=s.created_at,
    )
    if detail:
        return SubmissionDetail(source_code=s.source_code, **data)
    return SubmissionOut(**data)


def _call_docker_judge(
    p: Problem,
    language: str,
    source_code: str,
    test_cases: Optional[List] = None,
    db: Optional[Session] = None,
) -> dict:
    mode = get_active_judge_mode(db)
    if not has_active_judge_configured(db):
        if mode == "vps":
            raise HTTPException(
                503,
                detail={
                    "code": "VPS_JUDGE_NOT_CONFIGURED",
                    "message": "VPS Judging Mode đang bật nhưng máy chủ chấm bài VPS (VPS_JUDGE_URL) chưa được cấu hình.",
                },
            )
        raise HTTPException(
            501,
            detail={
                "code": "JUDGE_NOT_CONFIGURED",
                "message": "Máy chủ chấm bài Docker (JUDGE_SERVER_URL / JUDGE_NODES) chưa được cấu hình.",
            },
        )
    if test_cases is not None:
        tcs = test_cases
    else:
        all_tcs = list(p.test_cases or [])
        non_q = [tc for tc in all_tcs if not getattr(tc, "is_quarantined", False)]
        tcs = non_q or all_tcs
    payload = {
        "language": language,
        "source_code": source_code,
        "time_limit_ms": p.time_limit_ms or 1000,
        "memory_limit_mb": p.memory_limit_mb or 512,
        "io_filename": p.io_filename,
        "test_cases": [
            {
                "id": tc.get("id") if isinstance(tc, dict) else tc.id,
                "input_data": (tc.get("input_data") if isinstance(tc, dict) else tc.input_data) or "",
                "expected_output": (tc.get("expected_output") if isinstance(tc, dict) else tc.expected_output) or "",
            }
            for tc in tcs
        ],
    }
    begin_contestant_judge()
    try:
        return call_judge_http("/judge", payload, method="POST", timeout=120 if mode == "vps" else 60, db=db, mode=mode)
    finally:
        end_contestant_judge()


_VERDICT_COLORS = {
    "AC": 0x10B981,
    "WA": 0xEF4444,
    "TLE": 0xF59E0B,
    "MLE": 0xF97316,
    "RTE": 0xEF4444,
    "CE": 0xA855F7,
}


def _notify_submission(db: Session, user: User, p: Problem, s: Submission) -> None:
    icon = "✅" if s.verdict == "AC" else "❌"
    score_txt = f" • {s.score:g}đ" if getattr(s, "score", None) is not None else ""
    push_notification(
        db,
        user.id,
        f"{icon} [{p.code}] {s.verdict} ({s.passed_tests}/{s.total_tests} test{score_txt})",
        f"Bài \"{p.title}\" ({s.language}) — {s.execution_time_ms} ms",
        kind="submission",
        link=f"/submissions/{s.id}",
    )
    if s.verdict == "AC":
        try:
            evaluate_and_award_badges(db, user.id)
        except Exception:
            pass
    notify_discord(
        f"📝 Nộp bài — [{p.code}] {p.title}",
        color=_VERDICT_COLORS.get(s.verdict, 0x38BDF8),
        fields=[
            {"name": "Người dùng", "value": format_user_label(user)},
            {"name": "Ngôn ngữ", "value": s.language},
            {"name": "Kết quả", "value": f"**{s.verdict}** ({s.passed_tests}/{s.total_tests} test)"},
            {"name": "Thời gian", "value": f"{s.execution_time_ms} ms"},
        ],
    )


@router.post("/sample")
def run_sample_on_server(
    body: SubmissionJudgeCreate,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    if user:
        require_not_temp_locked(user)
    p = db.get(Problem, body.problem_id)
    if not p:
        raise HTTPException(404, "Problem not found")
    _check_access(db, p, user, body.contest_id)

    samples = [tc for tc in (p.test_cases or []) if tc.is_sample]
    if not samples and (p.sample_input or p.sample_output):
        samples = [{"id": 0, "input_data": p.sample_input or "", "expected_output": p.sample_output or ""}]

    res = _call_docker_judge(p, body.language, body.source_code, test_cases=samples, db=db)
    enriched = []
    for idx, r in enumerate(res.get("test_results", [])):
        tc = samples[idx] if idx < len(samples) else None
        inp = (tc.get("input_data") if isinstance(tc, dict) else getattr(tc, "input_data", "")) if tc else ""
        exp = (tc.get("expected_output") if isinstance(tc, dict) else getattr(tc, "expected_output", "")) if tc else ""
        enriched.append({
            "verdict": r.get("verdict"),
            "time_ms": r.get("time_ms", 0),
            "input": inp,
            "expected": exp,
            "output": r.get("output", ""),
            "stderr": r.get("stderr", ""),
        })
    notify_discord(
        f"🧪 Chạy thử mẫu — [{p.code}] {p.title}",
        color=0x10B981 if res.get("verdict") == "AC" else 0xF59E0B,
        fields=[
            {"name": "Người dùng", "value": format_user_label(user)},
            {"name": "Ngôn ngữ", "value": body.language},
            {
                "name": "Kết quả mẫu",
                "value": f"{res.get('verdict', 'AC')} ({int(res.get('passed_tests', 0))}/{int(res.get('total_tests', len(samples)))})",
            },
        ],
    )
    return {
        "verdict": res.get("verdict", "AC"),
        "execution_time_ms": int(res.get("execution_time_ms", 0)),
        "passed_tests": int(res.get("passed_tests", 0)),
        "total_tests": int(res.get("total_tests", len(samples))),
        "compile_output": res.get("compile_output", "") or "",
        "test_results": enriched,
        "effective_memory_limit_mb": res.get("effective_memory_limit_mb"),
        "requested_memory_limit_mb": res.get("requested_memory_limit_mb"),
        "memory_capped": bool(res.get("memory_capped", False)),
        "infrastructure_memory_cap_hit": bool(res.get("infrastructure_memory_cap_hit", False)),
    }


@router.post("/judge", response_model=SubmissionJudgeOut, status_code=201)
def judge_and_create_submission(
    body: SubmissionJudgeCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_not_temp_locked(user)
    p = db.get(Problem, body.problem_id)
    if not p:
        raise HTTPException(404, "Problem not found")
    _check_access(db, p, user, body.contest_id)

    res = _call_docker_judge(p, body.language, body.source_code, db=db)
    test_results = res.get("test_results", []) or []
    score, breakdown = evaluate_subtasks(p, list(p.test_cases or []), test_results)
    s = Submission(
        user_id=user.id,
        problem_id=p.id,
        contest_id=body.contest_id,
        language=body.language,
        source_code=body.source_code,
        verdict=res.get("verdict", "RTE"),
        verdict_source="server",
        execution_time_ms=int(res.get("execution_time_ms", 0)),
        passed_tests=int(res.get("passed_tests", 0)),
        total_tests=int(res.get("total_tests", len(p.test_cases or []))),
        score=score,
        subtask_results=json.dumps(breakdown, ensure_ascii=False) if breakdown else None,
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    s.user, s.problem = user, p
    _notify_submission(db, user, p, s)
    out_dict = _out(s).model_dump()
    return SubmissionJudgeOut(
        **out_dict,
        compile_output=res.get("compile_output", "") or "",
        test_results=test_results,
        subtask_breakdown=breakdown,
        effective_memory_limit_mb=res.get("effective_memory_limit_mb"),
        requested_memory_limit_mb=res.get("requested_memory_limit_mb"),
        memory_capped=bool(res.get("memory_capped", False)),
        infrastructure_memory_cap_hit=bool(res.get("infrastructure_memory_cap_hit", False)),
    )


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

    # Khi Server Judge (Docker hoặc VPS Judging Mode) được bật, KHÔNG chấp nhận verdict tự báo từ client (chống fake AC qua curl)
    if is_vps_judging_mode(db) or bool(get_judge_nodes()):
        res = _call_docker_judge(p, body.language, body.source_code, db=db)
        test_results = res.get("test_results", []) or []
        score, breakdown = evaluate_subtasks(p, list(p.test_cases or []), test_results)
        s = Submission(
            user_id=user.id,
            problem_id=p.id,
            contest_id=body.contest_id,
            language=body.language,
            source_code=body.source_code,
            verdict=res.get("verdict", "RTE"),
            verdict_source="server",
            execution_time_ms=int(res.get("execution_time_ms", 0)),
            passed_tests=int(res.get("passed_tests", 0)),
            total_tests=int(res.get("total_tests", len(p.test_cases or []))),
            score=score,
            subtask_results=json.dumps(breakdown, ensure_ascii=False) if breakdown else None,
        )
        db.add(s)
        db.commit()
        db.refresh(s)
        s.user, s.problem = user, p
        _notify_submission(db, user, p, s)
        return _out(s)

    if body.passed_tests > body.total_tests:
        raise HTTPException(400, "passed_tests > total_tests")

    payload = body.model_dump()
    payload.pop("verdict_source", None)
    s = Submission(user_id=user.id, verdict_source="client", **payload)
    db.add(s)
    db.commit()
    s.user, s.problem = user, p
    _notify_submission(db, user, p, s)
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

    is_own_filter = mine or (current is not None and user_id is not None and user_id == current.id)
    if dt_lvt:
        stmt = stmt.where(Submission.problem_id.in_(locked_pids))
    elif locked_pids and not is_own_filter and not (include_all and current and current.role == "admin"):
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
        c = db.get(Contest, contest_id)
        if c and (c.start_time <= datetime.utcnow() <= c.end_time) and (not current or current.role != "admin"):
            if not current:
                return []
            user_id = current.id
        stmt = stmt.where(Submission.contest_id == contest_id)
    if verdict and verdict != "ALL":
        stmt = stmt.where(Submission.verdict == verdict)
    if language and language != "ALL":
        stmt = stmt.where(Submission.language == language)
    if since_id:
        stmt = stmt.where(Submission.id > since_id)

    return [_out(s) for s in db.scalars(stmt.offset(offset).limit(limit)).all()]


@router.get("/stats")
def submission_verdict_stats(
    db: Session = Depends(get_db),
    current: Optional[User] = Depends(get_optional_user),
):
    """Public verdict breakdown across accessible submissions for pie chart."""
    from sqlalchemy import func as _func

    locked_pids = get_dt_lvt_locked_problem_ids(db)
    stmt = select(Submission.verdict, _func.count(Submission.id))
    if locked_pids and not has_role_access(current, "H/S đội tuyển LVT"):
        stmt = stmt.where(Submission.problem_id.notin_(locked_pids))
    rows = db.execute(stmt.group_by(Submission.verdict)).all()
    counts = {str(v): int(c) for v, c in rows if v}
    total = sum(counts.values())
    return {"total": total, "verdicts": counts}


def _can_view_submission_code(db: Session, s: Submission, current: Optional[User]) -> bool:
    if current is not None and (current.role == "admin" or current.id == s.user_id):
        return True
    if s.contest_id:
        c = db.get(Contest, s.contest_id)
        if c and c.start_time <= datetime.utcnow() <= c.end_time:
            return False
    return bool(getattr(s, "is_shared", False))


@router.get("/compare")
def compare_submissions(
    a: int = Query(...),
    b: int = Query(...),
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
):
    """Compare two submissions side-by-side with line diff."""
    import difflib

    sa = db.get(Submission, a)
    sb = db.get(Submission, b)
    if not sa or not sb:
        raise HTTPException(404, "Không tìm thấy một hoặc cả hai bài nộp")

    locked_pids = get_dt_lvt_locked_problem_ids(db)
    for s in (sa, sb):
        if s.problem_id in locked_pids:
            if current.role != "admin" and current.id != s.user_id:
                raise HTTPException(403, "Chỉ Admin và tác giả mới có thể xem mã nguồn bài nộp ĐT LVT.")
        elif not _can_view_submission_code(db, s, current):
            raise HTTPException(403, "Mã nguồn bài nộp này ở chế độ riêng tư.")

    lines_a = (sa.source_code or "").splitlines()
    lines_b = (sb.source_code or "").splitlines()
    diff_lines = list(
        difflib.unified_diff(
            lines_a,
            lines_b,
            fromfile=f"#{sa.id} ({sa.user.username if sa.user else '?'})",
            tofile=f"#{sb.id} ({sb.user.username if sb.user else '?'})",
            lineterm="",
        )
    )
    return {
        "a": _out(sa, detail=True),
        "b": _out(sb, detail=True),
        "diff_lines": diff_lines,
    }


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
    if s.contest_id:
        c = db.get(Contest, s.contest_id)
        if c and c.start_time <= datetime.utcnow() <= c.end_time:
            if not current or (current.role != "admin" and current.id != s.user_id):
                raise HTTPException(403, "Không thể xem chi tiết bài nộp của người khác khi kỳ thi đang diễn ra.")
    out = _out(s, detail=True)
    if not _can_view_submission_code(db, s, current):
        out.source_code = "// Mã nguồn được giữ riêng tư bởi tác giả."
    return out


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


def _rejudge_submission_obj(db: Session, s: Submission) -> bool:
    p = s.problem or db.get(Problem, s.problem_id)
    if not p:
        return False
    res = _call_docker_judge(p, s.language, s.source_code, db=db)
    test_results = res.get("test_results", []) or []
    score, breakdown = evaluate_subtasks(p, list(p.test_cases or []), test_results)
    s.verdict = res.get("verdict", "RTE")
    s.verdict_source = "server"
    s.execution_time_ms = int(res.get("execution_time_ms", 0))
    s.passed_tests = int(res.get("passed_tests", 0))
    s.total_tests = int(res.get("total_tests", len(p.test_cases or [])))
    s.score = score
    s.subtask_results = json.dumps(breakdown, ensure_ascii=False) if breakdown else None
    db.commit()
    db.refresh(s)
    return True


def start_rejudge_batch(submission_ids: List[int]) -> None:
    import threading
    from ..database import SessionLocal

    def _worker() -> None:
        db = SessionLocal()
        try:
            for sid in submission_ids:
                s = db.get(Submission, sid)
                if not s:
                    continue
                try:
                    _rejudge_submission_obj(db, s)
                except Exception:
                    pass
        finally:
            db.close()

    threading.Thread(target=_worker, daemon=True).start()


@router.post("/{sid}/rejudge", response_model=SubmissionOut)
def rejudge_submission(
    sid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    s = db.get(Submission, sid)
    if not s:
        raise HTTPException(404, "Submission not found")
    _rejudge_submission_obj(db, s)
    return _out(s)


@router.post("/{sid}/share")
def toggle_share_submission(
    sid: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    s = db.get(Submission, sid)
    if not s:
        raise HTTPException(404, "Submission not found")
    if s.user_id != user.id and user.role != "admin":
        raise HTTPException(403, "Chỉ tác giả hoặc Admin mới có thể chia sẻ bài nộp này.")
    if s.verdict != "AC":
        raise HTTPException(400, "Chỉ có thể chia sẻ bài nộp đạt AC.")
    if s.contest_id:
        c = db.get(Contest, s.contest_id)
        if c and c.end_time >= datetime.utcnow() and user.role != "admin":
            raise HTTPException(400, "Chỉ được chia sẻ code AC sau khi kỳ thi kết thúc.")
    s.is_shared = not bool(getattr(s, "is_shared", False))
    db.commit()
    return {"is_shared": s.is_shared}
