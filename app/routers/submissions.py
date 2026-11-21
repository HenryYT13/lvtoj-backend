import json
import re
import urllib.error
import urllib.request
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .. import config
from ..languages import LANGUAGE_MAP, get_languages_with_availability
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
        created_at=s.created_at,
    )
    if detail:
        return SubmissionDetail(source_code=s.source_code, **data)
    return SubmissionOut(**data)


def _normalize_output(s: str) -> List[str]:
    lines = [line.rstrip() for line in (s or "").replace("\r\n", "\n").split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return lines


def _judge_special_mode(
    p: Problem,
    language: str,
    source_code: str,
    test_cases: Optional[List] = None,
    is_sample: bool = False,
) -> Optional[dict]:
    """Handle non-compiled special modes (output_only, text, scratch) uniformly."""
    spec = LANGUAGE_MAP.get(language)
    if not spec or spec.mode in ("compiled", "interpreted"):
        return None

    tcs = test_cases if test_cases is not None else (p.test_cases or [])
    if spec.mode == "scratch":
        raise HTTPException(
            400,
            "Scratch (.sb3) chưa hỗ trợ chấm tự động trong Docker sandbox.",
        )
    if spec.mode == "text":
        if is_sample:
            raise HTTPException(
                400,
                "Ngôn ngữ TEXT không thực thi được — hãy bấm Nộp bài để lưu bài làm dạng văn bản.",
            )
        return {
            "verdict": "PENDING",
            "execution_time_ms": 0,
            "passed_tests": 0,
            "total_tests": len(tcs),
            "compile_output": "",
            "test_results": [],
        }
    if spec.mode == "output_only":
        sections = re.split(r"(?m)^===\s*TEST\s+\d+\s*===\s*$", source_code or "")
        has_sections = len(sections) > 1
        if has_sections and sections[0].strip() == "":
            sections = sections[1:]
        passed = 0
        overall = "AC"
        results = []
        for idx, tc in enumerate(tcs):
            exp = (tc.get("expected_output") if isinstance(tc, dict) else tc.expected_output) or ""
            actual = sections[idx] if (has_sections and idx < len(sections)) else (source_code or "")
            ok = _normalize_output(actual) == _normalize_output(exp)
            v = "AC" if ok else "WA"
            if ok:
                passed += 1
            elif overall == "AC":
                overall = "WA"
            results.append({"index": idx + 1, "verdict": v, "time_ms": 0, "output": actual[:2000], "stderr": ""})
        return {
            "verdict": overall,
            "execution_time_ms": 0,
            "passed_tests": passed,
            "total_tests": len(tcs),
            "compile_output": "",
            "test_results": results,
        }
    return None


def _call_docker_judge(p: Problem, language: str, source_code: str, test_cases: Optional[List] = None, is_sample: bool = False) -> dict:
    special = _judge_special_mode(p, language, source_code, test_cases=test_cases, is_sample=is_sample)
    if special is not None:
        return special
    if not config.JUDGE_SERVER_URL:
        raise HTTPException(
            501,
            detail={
                "code": "JUDGE_NOT_CONFIGURED",
                "message": "Máy chủ chấm bài Docker (JUDGE_SERVER_URL) chưa được cấu hình.",
            },
        )
    tcs = test_cases if test_cases is not None else (p.test_cases or [])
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
    headers = {"Content-Type": "application/json"}
    if config.JUDGE_API_TOKEN:
        headers["X-Judge-Token"] = config.JUDGE_API_TOKEN

    req = urllib.request.Request(
        f"{config.JUDGE_SERVER_URL}/judge",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")
        raise HTTPException(502, f"Lỗi từ Docker Judge Server ({e.code}): {detail or e.reason}")
    except Exception as e:
        raise HTTPException(502, f"Không kết nối được tới Docker Judge Server: {e}")


@router.get("/languages")
def list_supported_languages():
    return {"languages": get_languages_with_availability()}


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

    res = _call_docker_judge(p, body.language, body.source_code, test_cases=samples, is_sample=True)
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
    return {
        "verdict": res.get("verdict", "AC"),
        "execution_time_ms": int(res.get("execution_time_ms", 0)),
        "passed_tests": int(res.get("passed_tests", 0)),
        "total_tests": int(res.get("total_tests", len(samples))),
        "compile_output": res.get("compile_output", "") or "",
        "test_results": enriched,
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

    res = _call_docker_judge(p, body.language, body.source_code)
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
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    s.user, s.problem = user, p
    out_dict = _out(s).model_dump()
    return SubmissionJudgeOut(
        **out_dict,
        compile_output=res.get("compile_output", "") or "",
        test_results=res.get("test_results", []) or [],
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

    # Special modes (output_only, text, scratch) are always handled server-side.
    special = _judge_special_mode(p, body.language, body.source_code)
    if special is not None or config.JUDGE_SERVER_URL:
        res = special if special is not None else _call_docker_judge(p, body.language, body.source_code)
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
        )
        db.add(s)
        db.commit()
        db.refresh(s)
        s.user, s.problem = user, p
        return _out(s)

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
