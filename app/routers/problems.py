from datetime import datetime
import json
import os
import random
import tempfile
from typing import List, Optional, Union

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..auth import (
    get_current_user,
    get_dt_lvt_locked_problem_ids,
    get_optional_user,
    has_role_access,
    require_admin,
    require_not_temp_locked,
)
from ..database import get_db
from ..models import Contest, ContestParticipant, ContestProblem, Exam, ExamProblem, Problem, ProblemBookmark, ProblemNote, ProblemRevision, Submission, TestCase, User
from ..export_service import build_problems_docx, build_themis_zip
from ..math_utils import normalize_math_markdown
from ..pdf2md_service import convert_pdf_to_markdown_files, translate_problem_to_english
from ..subtask_service import compute_subtask_assignments, get_problem_subtasks, parse_subtasks_from_statement
from ..statement_integrity_service import (
    analyze_statement_content,
    classify_statement_change,
    enqueue_statement_validation_job,
    maybe_enqueue_statement_validation,
    normalize_statement_deterministic,
)
from ..test_integrity_service import maybe_enqueue_on_mutation
from ..config import DEFAULT_TEST_COUNT, MAX_TEST_COUNT, TESTGEN_BATCH_SIZE_MAX, TESTGEN_BATCH_SIZE_MIN
from ..testgen_service import generate_tests_with_groq, generate_verified_tests_with_ai
from ..schemas import (
    BulkProblemCreateRequest,
    ClientRenderErrorReport,
    DirectoryImportRequest,
    DirectoryScanRequest,
    GenerateTestsRequest,
    GenerateTestsResponse,
    ProblemCreate,
    ProblemListItem,
    ProblemOut,
    ProblemUpdate,
    TestCaseCreate,
    TestCaseOut,
)
from ..themis_importer import import_themis_contest_db, inspect_themis_directory

router = APIRouter(prefix="/api/problems", tags=["problems"])


def _get(db: Session, pid: Union[int, str]) -> Problem:
    pid_str = str(pid).strip()
    p = None
    if pid_str.isdigit():
        p = db.get(Problem, int(pid_str))
    if not p:
        p = db.scalar(select(Problem).where(Problem.code == pid_str))
    if not p:
        p = db.scalar(select(Problem).where(Problem.code.ilike(pid_str)))
    if not p:
        raise HTTPException(404, "Problem not found")
    return p


def _check_access(db: Session, p: Problem, user: Optional[User], contest_id: Optional[int] = None):
    """Ensure user has role access and problem visibility."""
    if user and user.role == "admin":
        return

    # Check direct allowed_role on problem
    p_role = getattr(p, "allowed_role", None)
    if p_role and not has_role_access(user, p_role):
        raise HTTPException(403, f"Bạn cần có role '{p_role}' để truy cập bài tập này.")

    # Check if problem is locked behind H/S đội tuyển LVT via an Exam or Contest
    locked_pids = get_dt_lvt_locked_problem_ids(db)
    if p.id in locked_pids and not has_role_access(user, "H/S đội tuyển LVT"):
        raise HTTPException(403, "Bạn cần có role 'H/S đội tuyển LVT' để truy cập bài tập này.")

    if p.is_public:
        return

    in_public_exam = db.scalar(
        select(ExamProblem)
        .join(Exam, Exam.id == ExamProblem.exam_id)
        .where(ExamProblem.problem_id == p.id, Exam.is_public == True)
    )
    if in_public_exam:
        return

    if contest_id:
        c = db.get(Contest, contest_id)
        if c:
            now = datetime.utcnow()
            if now >= c.start_time:
                # Check if problem is in contest
                in_contest = db.scalar(
                    select(ContestProblem).where(
                        ContestProblem.contest_id == c.id,
                        ContestProblem.problem_id == p.id,
                    )
                )
                if in_contest:
                    if not c.password_hash:
                        return
                    if user:
                        is_joined = db.scalar(
                            select(ContestParticipant).where(
                                ContestParticipant.contest_id == c.id,
                                ContestParticipant.user_id == user.id,
                            )
                        )
                        if is_joined:
                            return

    raise HTTPException(403, "Bài tập này đang ở chế độ riêng tư (chỉ mở trong kỳ thi)")


def _can_see_editorial(db: Session, p: Problem, user: Optional[User], contest_id: Optional[int] = None) -> bool:
    if not getattr(p, "editorial_md", None):
        return False
    if user and user.role == "admin":
        return True
    if user:
        ac = db.scalar(
            select(Submission.id).where(
                Submission.user_id == user.id,
                Submission.problem_id == p.id,
                Submission.verdict == "AC",
            )
        )
        if ac is not None:
            return True
    if contest_id is not None:
        c = db.get(Contest, contest_id)
        if c and c.end_time < datetime.utcnow():
            return True
    return False


def _to_out(p: Problem, can_see_editorial: bool = True) -> ProblemOut:
    out = ProblemOut.model_validate(p)
    if out.statement_md:
        out.statement_md = normalize_math_markdown(out.statement_md, lang="vi")
    if out.statement_md_en:
        out.statement_md_en = normalize_math_markdown(out.statement_md_en, lang="en")
    out.samples = [TestCaseOut.model_validate(t) for t in p.test_cases if t.is_sample]
    if getattr(p, "editorial_md", None) and not can_see_editorial:
        out.editorial_md = None
        out.editorial_locked = True
    else:
        out.editorial_locked = False
    return out


def _norm_io(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    import re
    s = str(name).strip()
    s = re.sub(r"\.(?:inp|out|in)$", "", s, flags=re.I).strip()
    s = re.sub(r"[^A-Za-z0-9_-]", "", s)
    return s.upper() or None


@router.get("", response_model=List[ProblemListItem])
def list_problems(
    q: Optional[str] = None,
    category: Optional[str] = None,
    tag: Optional[str] = None,
    difficulty: Optional[str] = None,
    hide_ac: bool = False,
    min_points: Optional[float] = None,
    max_points: Optional[float] = None,
    include_private: bool = False,
    dt_lvt: bool = False,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    stmt = select(Problem).order_by(Problem.id)
    locked_pids = get_dt_lvt_locked_problem_ids(db)

    if dt_lvt:
        if not has_role_access(user, "H/S đội tuyển LVT"):
            raise HTTPException(403, "Bạn cần có role 'H/S đội tuyển LVT' để truy cập mục này.")
        if not locked_pids:
            return []
        stmt = stmt.where(Problem.id.in_(locked_pids))
    else:
        # 1. Privacy filter: public only unless admin explicitly requests include_private
        if not (user and user.role == "admin" and include_private):
            stmt = stmt.where(Problem.is_public == True)
            if locked_pids:
                stmt = stmt.where(Problem.id.notin_(locked_pids))

    # 2. Filters
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Problem.code.ilike(like), Problem.title.ilike(like)))
    if category and category != "Tất cả":
        stmt = stmt.where(Problem.category == category)
    if tag:
        stmt = stmt.where(Problem.tags.ilike(f"%{tag.strip()}%"))
    if difficulty and difficulty != "Tất cả":
        stmt = stmt.where(Problem.difficulty == difficulty)
    if min_points is not None:
        stmt = stmt.where(Problem.points >= min_points)
    if max_points is not None:
        stmt = stmt.where(Problem.points <= max_points)

    problems = db.scalars(stmt).all()

    # Calculate statistics: AC count, Total submissions, % AC
    ac_counts = dict(
        db.execute(
            select(Submission.problem_id, func.count(func.distinct(Submission.user_id)))
            .where(Submission.verdict == "AC")
            .group_by(Submission.problem_id)
        ).all()
    )

    total_subs = dict(
        db.execute(
            select(Submission.problem_id, func.count(Submission.id)).group_by(Submission.problem_id)
        ).all()
    )

    ac_subs = dict(
        db.execute(
            select(Submission.problem_id, func.count(Submission.id))
            .where(Submission.verdict == "AC")
            .group_by(Submission.problem_id)
        ).all()
    )

    solved_set = set()
    attempted_set = set()
    if user:
        user_subs = db.execute(
            select(Submission.problem_id, Submission.verdict).where(Submission.user_id == user.id)
        ).all()
        for pid, v in user_subs:
            attempted_set.add(pid)
            if v == "AC":
                solved_set.add(pid)

    out = []
    for p in problems:
        if hide_ac and p.id in solved_set:
            continue

        tot = total_subs.get(p.id, 0)
        ac_tot = ac_subs.get(p.id, 0)
        rate = round((ac_tot / tot * 100.0), 1) if tot > 0 else 0.0

        out.append(
            ProblemListItem(
                id=p.id,
                code=p.code,
                title=p.title,
                title_en=getattr(p, "title_en", None),
                difficulty=p.difficulty,
                tags=p.tags or "",
                category=p.category or "HSG THPT",
                year=getattr(p, "year", 2026) or 2026,
                points=p.points if p.points is not None else 100.0,
                is_public=p.is_public,
                solved=p.id in solved_set,
                attempted=(p.id in attempted_set and p.id not in solved_set),
                solved_count=ac_counts.get(p.id, 0),
                total_submissions=tot,
                ac_rate=rate,
            )
        )

    return out


@router.get("/categories", response_model=List[str])
def list_categories(db: Session = Depends(get_db)):
    cats = db.scalars(select(Problem.category).where(Problem.is_public == True).distinct()).all()
    out = sorted(set(c for c in cats if c))
    return out


@router.get("/tags", response_model=List[str])
def list_tags(db: Session = Depends(get_db)):
    tags = set()
    for t in db.scalars(select(Problem.tags).where(Problem.is_public == True)).all():
        tags.update(x.strip() for x in (t or "").split(",") if x.strip())
    return sorted(tags)


@router.get("/favourites/mine", response_model=List[int])
def my_favourites(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return list(db.scalars(select(ProblemBookmark.problem_id).where(ProblemBookmark.user_id == user.id)).all())


@router.get("/random")
def get_random_problem(
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    stmt = select(Problem.id).where(Problem.is_public == True)
    locked_pids = get_dt_lvt_locked_problem_ids(db)
    if locked_pids:
        stmt = stmt.where(Problem.id.notin_(locked_pids))
    if user:
        solved = select(Submission.problem_id).where(
            Submission.user_id == user.id, Submission.verdict == "AC"
        )
        unsolved_ids = db.scalars(stmt.where(Problem.id.not_in(solved))).all()
        if unsolved_ids:
            return {"id": random.choice(unsolved_ids)}

    all_ids = db.scalars(stmt).all()
    if not all_ids:
        raise HTTPException(404, "No problems available")
    return {"id": random.choice(all_ids)}


def _maybe_translate_en(db: Session, p: Problem, lang: Optional[str]):
    if lang == "en" and p.statement_md and not getattr(p, "statement_md_en", None):
        try:
            t_en, s_en = translate_problem_to_english(p.title, p.statement_md, db=db)
            if s_en and s_en != p.statement_md:
                p.title_en = t_en
                p.statement_md_en = normalize_math_markdown(s_en, lang="en")
                db.commit()
                db.refresh(p)
        except Exception:
            pass


@router.get("/{pid}", response_model=ProblemOut)
def get_problem(
    pid: str,
    contest_id: Optional[int] = None,
    lang: Optional[str] = None,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    p = _get(db, pid)
    _check_access(db, p, user, contest_id)
    _maybe_translate_en(db, p, lang)
    return _to_out(p, can_see_editorial=_can_see_editorial(db, p, user, contest_id))


@router.get("/by-code/{code}", response_model=ProblemOut)
def get_problem_by_code(
    code: str,
    contest_id: Optional[int] = None,
    lang: Optional[str] = None,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    p = db.scalar(select(Problem).where(Problem.code == code))
    if not p:
        raise HTTPException(404, "Problem not found")
    _check_access(db, p, user, contest_id)
    _maybe_translate_en(db, p, lang)
    return _to_out(p, can_see_editorial=_can_see_editorial(db, p, user, contest_id))


@router.get("/{pid}/judge-tests", response_model=List[TestCaseOut])
def judge_tests(
    pid: str,
    contest_id: Optional[int] = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """All active (non-quarantined) test cases needed by the in-browser judge for a full submission."""
    require_not_temp_locked(user)
    p = _get(db, pid)
    _check_access(db, p, user, contest_id)
    active = [tc for tc in (p.test_cases or []) if not getattr(tc, "is_quarantined", False)]
    return active or list(p.test_cases or [])


# ---------- admin ----------
@router.post("", response_model=ProblemOut, status_code=201)
def create_problem(body: ProblemCreate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    data = body.model_dump(exclude={"test_cases"})
    data["io_filename"] = _norm_io(data.get("io_filename"))
    if data.get("statement_md") and (not data.get("statement_md_en") or not data.get("title_en")):
        try:
            t_en, s_en = translate_problem_to_english(data.get("title", ""), data["statement_md"], db=db)
            if not data.get("title_en") and t_en:
                data["title_en"] = t_en
            if not data.get("statement_md_en") and s_en:
                data["statement_md_en"] = s_en
        except Exception:
            pass
    if not data.get("subtask_config") and data.get("statement_md"):
        parsed_subs = parse_subtasks_from_statement(data["statement_md"])
        if parsed_subs:
            data["subtask_config"] = json.dumps(parsed_subs, ensure_ascii=False)
    p = Problem(**data)
    tcs = [TestCase(**tc.model_dump()) for tc in body.test_cases]
    if data.get("subtask_config") and tcs and all(tc.subtask is None for tc in tcs):
        subs = json.loads(data["subtask_config"])
        assigns = compute_subtask_assignments(len(tcs), subs)
        for tc, sid in zip(tcs, assigns):
            tc.subtask = sid
    p.test_cases = tcs
    db.add(p)
    db.commit()
    db.refresh(p)
    if tcs:
        maybe_enqueue_on_mutation(db, p.id, trigger="test_created", requested_by=admin.id)
    maybe_enqueue_statement_validation(db, p.id, trigger="problem_created", requested_by=admin.id)
    return _to_out(p)


@router.put("/{pid}", response_model=ProblemOut)
def update_problem(pid: str, body: ProblemUpdate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    p = _get(db, pid)
    data = body.model_dump(exclude_unset=True)
    tc_subtasks = data.pop("test_case_subtasks", None)

    # Save revision snapshot if title, statement_md, or subtask_config is changing
    if any(k in data and data[k] != getattr(p, k) for k in ("title", "statement_md", "subtask_config")):
        db.add(
            ProblemRevision(
                problem_id=p.id,
                editor_id=admin.id,
                title=p.title,
                statement_md=p.statement_md or "",
                subtask_config=p.subtask_config,
                note="Lưu tự động trước khi cập nhật",
            )
        )

    old_stmt_md = p.statement_md or ""
    if "io_filename" in data:
        data["io_filename"] = _norm_io(data["io_filename"])
    for k, v in data.items():
        setattr(p, k, v)

    if isinstance(tc_subtasks, list):
        sub_map = {int(item["id"]): item.get("subtask") for item in tc_subtasks if "id" in item}
        for tc in p.test_cases:
            if tc.id in sub_map:
                tc.subtask = int(sub_map[tc.id]) if sub_map[tc.id] is not None else None

    stmt_edited = any(k in data for k in ("statement_md", "statement_md_en", "editorial_md"))
    semantic_test_trigger = any(k in data for k in ("subtask_config", "sample_input", "sample_output", "io_filename")) or isinstance(tc_subtasks, list)
    if "statement_md" in data and classify_statement_change(old_stmt_md, p.statement_md or "") == "semantic_risk":
        semantic_test_trigger = True

    if stmt_edited:
        p.statement_integrity_status = "UNVERIFIED"
    if semantic_test_trigger:
        p.integrity_status = "UNVERIFIED"

    db.commit()
    db.refresh(p)
    if semantic_test_trigger:
        maybe_enqueue_on_mutation(db, p.id, trigger="problem_changed", requested_by=admin.id)
    if stmt_edited:
        maybe_enqueue_statement_validation(db, p.id, trigger="problem_edited", requested_by=admin.id)
    return _to_out(p)


@router.delete("/{pid}", status_code=204)
def delete_problem(pid: str, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    p = _get(db, pid)
    db.delete(p)
    db.commit()
    return Response(status_code=204)


@router.post("/{pid}/rejudge")
def rejudge_problem(pid: str, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    from ..judge_pool import has_active_judge_configured
    from .submissions import start_rejudge_batch

    if not has_active_judge_configured(db):
        raise HTTPException(501, "Máy chủ chấm bài chưa được cấu hình.")
    p = _get(db, pid)
    sub_ids = list(db.scalars(select(Submission.id).where(Submission.problem_id == p.id).order_by(Submission.id.asc())).all())
    if sub_ids:
        start_rejudge_batch(sub_ids)
    return {"status": "started", "total": len(sub_ids)}


@router.post("/{pid}/ai-partition-subtasks")
def ai_partition_subtasks(
    pid: str,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Re-read statement, extract subtasks, and partition test cases proportionally."""
    p = _get(db, pid)
    statement = p.statement_md or ""
    subtasks = parse_subtasks_from_statement(statement)
    if not subtasks:
        raise HTTPException(
            400,
            "Không tìm thấy cấu trúc Subtask/Ràng buộc nào trong đề bài (ví dụ: 'Subtask 1: 50% số điểm' hoặc 'Ràng buộc 1: ...').",
        )

    p.subtask_config = json.dumps(subtasks, ensure_ascii=False)
    tcs = db.query(TestCase).filter(TestCase.problem_id == p.id).order_by(TestCase.order_index.asc(), TestCase.id.asc()).all()
    assigned_count = 0
    if tcs:
        assigns = compute_subtask_assignments(len(tcs), subtasks)
        for idx, tc in enumerate(tcs):
            tc.subtask = assigns[idx] if idx < len(assigns) else int(subtasks[-1].get("id", len(subtasks)))
            assigned_count += 1

    db.commit()
    db.refresh(p)
    return {
        "ok": True,
        "problem_id": p.id,
        "subtasks": subtasks,
        "assigned_tests": assigned_count,
        "tests": [{"id": tc.id, "order_index": tc.order_index, "subtask": tc.subtask} for tc in tcs],
    }


@router.get("/{pid}/tests", response_model=List[TestCaseOut])
def list_tests(pid: str, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return _get(db, pid).test_cases


@router.put("/{pid}/tests", response_model=List[TestCaseOut])
def replace_tests(pid: str, body: List[TestCaseCreate], db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    p = _get(db, pid)
    p.test_cases = [TestCase(**tc.model_dump()) for tc in body]
    p.integrity_status = "UNVERIFIED"
    db.commit()
    db.refresh(p)
    maybe_enqueue_on_mutation(db, p.id, trigger="test_modified", requested_by=admin.id)
    return p.test_cases


@router.post("/{pid}/tests", response_model=TestCaseOut, status_code=201)
def add_test(pid: str, body: TestCaseCreate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    p = _get(db, pid)
    tc = TestCase(problem_id=p.id, **body.model_dump())
    p.integrity_status = "UNVERIFIED"
    db.add(tc)
    db.commit()
    maybe_enqueue_on_mutation(db, p.id, trigger="test_created", requested_by=admin.id)
    return tc


@router.put("/{pid}/tests/{tid}", response_model=TestCaseOut)
def update_test(pid: str, tid: int, body: TestCaseCreate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    p = _get(db, pid)
    tc = db.get(TestCase, tid)
    if not tc or tc.problem_id != p.id:
        raise HTTPException(404, "Test case not found")
    for k, v in body.model_dump().items():
        setattr(tc, k, v)
    tc.integrity_status = "UNVERIFIED"
    p.integrity_status = "UNVERIFIED"
    db.commit()
    maybe_enqueue_on_mutation(db, p.id, trigger="test_modified", requested_by=admin.id)
    return tc


@router.delete("/{pid}/tests/{tid}", status_code=204)
def delete_test(pid: str, tid: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    p = _get(db, pid)
    tc = db.get(TestCase, tid)
    if not tc or tc.problem_id != p.id:
        raise HTTPException(404, "Test case not found")
    db.delete(tc)
    p.integrity_status = "UNVERIFIED"
    db.commit()
    maybe_enqueue_on_mutation(db, p.id, trigger="test_modified", requested_by=admin.id)
    return Response(status_code=204)


@router.post("/themis/scan")
def scan_themis_dir(body: DirectoryScanRequest, _: User = Depends(require_admin)):
    try:
        return inspect_themis_directory(body.path)
    except Exception as e:
        raise HTTPException(400, str(e))


@router.post("/themis/import")
def import_themis_dir(body: DirectoryImportRequest, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    try:
        return import_themis_contest_db(
            db=db,
            directory_path=body.path,
            category=body.category or "Chưa phân loại",
            is_public=bool(body.is_public),
            default_difficulty=body.default_difficulty or "easy",
            default_points=body.default_points or 100.0,
        )
    except Exception as e:
        raise HTTPException(400, str(e))


@router.post("/bulk-create", status_code=201)
def bulk_create_problems(body: BulkProblemCreateRequest, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    results = []
    for item in body.problems:
        data = item.model_dump(exclude={"test_cases"})
        data["io_filename"] = _norm_io(data.get("io_filename") or item.code)
        if data.get("statement_md") and (not data.get("statement_md_en") or not data.get("title_en")):
            try:
                t_en, s_en = translate_problem_to_english(data.get("title", ""), data["statement_md"], db=db)
                if not data.get("title_en") and t_en:
                    data["title_en"] = t_en
                if not data.get("statement_md_en") and s_en:
                    data["statement_md_en"] = s_en
            except Exception:
                pass

        if not data.get("subtask_config") and data.get("statement_md"):
            parsed_subs = parse_subtasks_from_statement(data["statement_md"])
            if parsed_subs:
                data["subtask_config"] = json.dumps(parsed_subs, ensure_ascii=False)

        # Always create a new problem with a new ID without overwriting existing problems
        p = Problem(**data)
        db.add(p)
        db.flush()

        tcs = [TestCase(problem_id=p.id, **tc.model_dump()) for tc in item.test_cases]
        if data.get("subtask_config") and tcs and all(tc.subtask is None for tc in tcs):
            subs = json.loads(data["subtask_config"])
            assigns = compute_subtask_assignments(len(tcs), subs)
            for tc, sid in zip(tcs, assigns):
                tc.subtask = sid
        p.test_cases = tcs
        db.commit()
        if tcs:
            maybe_enqueue_on_mutation(db, p.id, trigger="problem_imported", requested_by=admin.id)
        maybe_enqueue_statement_validation(db, p.id, trigger="problem_imported", requested_by=admin.id)
        results.append({"id": p.id, "code": p.code, "title": p.title, "test_count": len(p.test_cases)})
    return results


@router.post("/pdf2md")
async def extract_pdf_markdown(
    file: UploadFile = File(...),
    api_key: Optional[str] = Form(None),
    _: User = Depends(require_admin),
):
    """Extract and split a contest PDF or DOCX (Word) into individual Markdown problems."""
    filename_lower = (file.filename or "").lower()
    if not (filename_lower.endswith(".pdf") or filename_lower.endswith(".docx")):
        raise HTTPException(400, "Vui lòng chọn tệp tin định dạng PDF hoặc Word (.docx)")

    suffix = ".docx" if filename_lower.endswith(".docx") else ".pdf"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        content = await file.read()
        tmp.write(content)
        tmp_path = tmp.name

    try:
        results = convert_pdf_to_markdown_files(
            pdf_path=tmp_path,
            api_key=api_key or None,
        )
        prob_items = results.get("problems", []) if isinstance(results, dict) else (results or [])
        # Validate & deterministically normalize every AI-extracted problem statement before persistence
        for item in prob_items:
            if not isinstance(item, dict):
                continue
            for field, lg in (("markdown", "vi"), ("markdown_en", "en")):
                raw_md = item.get(field)
                if not raw_md:
                    continue
                analysis = analyze_statement_content(raw_md, lang=lg)
                if analysis["status"] == "REPAIRED" and analysis["change_classification"] == "presentation_only":
                    item[field] = analysis["proposed_content"]
                item[f"{field}_integrity"] = {
                    "status": analysis["status"],
                    "error_categories": analysis["error_categories"],
                    "issues": analysis["issues_after"] if analysis["status"] == "REPAIRED" else analysis["issues_before"],
                }
        if isinstance(results, dict):
            return {
                "filename": file.filename,
                "count": len(prob_items),
                "exam_info": results.get("exam_info", {}),
                "problems": prob_items,
            }
        return {
            "filename": file.filename,
            "count": len(prob_items),
            "problems": prob_items,
        }
    except Exception as e:
        raise HTTPException(500, f"Lỗi khi trích xuất tài liệu đề thi: {str(e)}")
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


@router.post("/ai-partition-all-subtasks")
def ai_partition_all_subtasks(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Batch re-read all problem statements, extract subtasks, and partition tests across all problems."""
    problems = db.query(Problem).all()
    updated_count = 0
    skipped_count = 0
    total_assigned_tests = 0
    results = []

    for p in problems:
        statement = p.statement_md or ""
        subtasks = parse_subtasks_from_statement(statement)
        if not subtasks:
            skipped_count += 1
            continue

        p.subtask_config = json.dumps(subtasks, ensure_ascii=False)
        tcs = db.query(TestCase).filter(TestCase.problem_id == p.id).order_by(TestCase.order_index.asc(), TestCase.id.asc()).all()
        if tcs:
            assigns = compute_subtask_assignments(len(tcs), subtasks)
            for idx, tc in enumerate(tcs):
                tc.subtask = assigns[idx] if idx < len(assigns) else int(subtasks[-1].get("id", len(subtasks)))
                total_assigned_tests += 1

        updated_count += 1
        results.append({
            "id": p.id,
            "code": p.code,
            "subtasks_count": len(subtasks),
            "test_count": len(tcs),
        })

    db.commit()
    return {
        "ok": True,
        "total_problems": len(problems),
        "updated_problems": updated_count,
        "skipped_problems": skipped_count,
        "total_assigned_tests": total_assigned_tests,
        "details": results,
    }


@router.get("/testgen/config")
def get_testgen_config(_: User = Depends(require_admin)):
    """Single source of truth for default test generation settings."""
    return {
        "default_test_count": DEFAULT_TEST_COUNT,
        "min_test_count": 1,
        "max_test_count": MAX_TEST_COUNT,
        "batch_size_min": TESTGEN_BATCH_SIZE_MIN,
        "batch_size_max": TESTGEN_BATCH_SIZE_MAX,
    }


@router.post("/generate-tests", response_model=GenerateTestsResponse)
async def generate_tests_for_problem(
    req: GenerateTestsRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Generate and deterministically sandbox-verify test cases from a problem statement.

    Enforces `DEFAULT_TEST_COUNT = 40` unless explicitly overridden and never reports
    SUCCESS (`completed` / `VERIFIED`) when `verified_count < requested_count`.
    """
    try:
        result = generate_verified_tests_with_ai(
            statement_md=req.statement_md,
            count=req.count,
            custom_prompt=req.custom_prompt,
            api_key=req.api_key or None,
            db=db,
            problem_id=req.problem_id,
            preserve_existing_tests=req.preserve_existing_tests,
            requested_by=admin.id,
        )
        final_tests = result.get("tests") or []
        subtasks = result.get("subtasks") or parse_subtasks_from_statement(req.statement_md)
        if subtasks and final_tests:
            assigns = compute_subtask_assignments(len(final_tests), subtasks)
            for idx, t in enumerate(final_tests):
                if isinstance(t, dict) and t.get("subtask") is None:
                    t["subtask"] = assigns[idx] if idx < len(assigns) else 1
        requested_count = int(result.get("requested_count") or DEFAULT_TEST_COUNT)
        verified_count = int(result.get("verified_count", len(final_tests)))
        return {
            "count": len(final_tests),
            "tests": final_tests,
            "subtasks": subtasks,
            "status": result.get("status", "incomplete"),
            "job_id": result.get("job_id"),
            "requested_count": requested_count,
            "generated_candidates_count": int(result.get("generated_candidates_count", len(final_tests))),
            "verified_count": verified_count,
            "rejected_count": int(result.get("rejected_count", 0)),
            "duplicate_count": int(result.get("duplicate_count", 0)),
            "remaining_count": max(0, requested_count - verified_count),
            "can_resume": bool(result.get("can_resume", False)),
            "verification_status": result.get("verification_status", "UNVERIFIED"),
            "requires_admin_review": bool(result.get("requires_admin_review", True)),
            "brute_verified": bool(result.get("brute_verified", False)),
            "reference_solution_code": result.get("reference_solution_code"),
            "brute_solution_code": result.get("brute_solution_code"),
            "validator_code": result.get("validator_code"),
            "generator_code": result.get("generator_code"),
            "constraints_json": result.get("constraints_json"),
            "verification_notes": result.get("verification_notes") or [],
        }
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"Lỗi khi sinh test bằng AI: {str(e)}")


@router.post("/{pid}/favourite")
def toggle_favourite(pid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = _get(db, pid)
    _check_access(db, p, user)
    existing = db.scalar(
        select(ProblemBookmark).where(ProblemBookmark.user_id == user.id, ProblemBookmark.problem_id == p.id)
    )
    if existing:
        db.delete(existing)
        db.commit()
        return {"favourited": False}
    db.add(ProblemBookmark(user_id=user.id, problem_id=p.id))
    db.commit()
    return {"favourited": True}


@router.get("/{pid}/note")
def get_problem_note(pid: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = _get(db, pid)
    note = db.scalar(
        select(ProblemNote).where(ProblemNote.user_id == user.id, ProblemNote.problem_id == p.id)
    )
    return {"content": note.content if note else "", "updated_at": note.updated_at if note else None}


@router.put("/{pid}/note")
def save_problem_note(pid: str, body: dict, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = _get(db, pid)
    content = str((body or {}).get("content") or "")[:10000]
    note = db.scalar(
        select(ProblemNote).where(ProblemNote.user_id == user.id, ProblemNote.problem_id == p.id)
    )
    if note:
        note.content = content
        note.updated_at = datetime.utcnow()
    else:
        note = ProblemNote(user_id=user.id, problem_id=p.id, content=content)
        db.add(note)
    db.commit()
    return {"status": "ok", "content": note.content}


@router.get("/{pid}/export-docx")
def export_problem_docx(pid: str, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    p = _get(db, pid)
    content = build_problems_docx([p], doc_title=f"{p.code} — {p.title}")
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{p.code}.docx"'},
    )


@router.get("/{pid}/export-themis")
def export_problem_themis(pid: str, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    p = _get(db, pid)
    content = build_themis_zip([p])
    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{p.code}-themis.zip"'},
    )


@router.get("/{pid}/revisions")
def list_problem_revisions(pid: str, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    p = _get(db, pid)
    rows = db.scalars(
        select(ProblemRevision)
        .where(ProblemRevision.problem_id == p.id)
        .order_by(ProblemRevision.created_at.desc())
        .limit(30)
    ).all()
    return [
        {
            "id": r.id,
            "title": r.title,
            "statement_md": r.statement_md,
            "subtask_config": r.subtask_config,
            "note": r.note,
            "editor": r.editor.username if r.editor else "admin",
            "created_at": r.created_at,
        }
        for r in rows
    ]


@router.post("/{pid}/revisions/{rev_id}/restore", response_model=ProblemOut)
def restore_problem_revision(
    pid: str,
    rev_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    p = _get(db, pid)
    rev = db.get(ProblemRevision, rev_id)
    if not rev or rev.problem_id != p.id:
        raise HTTPException(404, "Không tìm thấy phiên bản này")
    db.add(
        ProblemRevision(
            problem_id=p.id,
            editor_id=admin.id,
            title=p.title,
            statement_md=p.statement_md or "",
            subtask_config=p.subtask_config,
            note=f"Lưu trước khi khôi phục phiên bản #{rev.id}",
        )
    )
    p.title = rev.title
    p.statement_md = rev.statement_md
    p.subtask_config = rev.subtask_config
    db.commit()
    db.refresh(p)
    return _to_out(p)


@router.get("/{pid}/shared-solutions")
def list_shared_solutions(
    pid: str,
    contest_id: Optional[int] = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    p = _get(db, pid)
    if contest_id is not None:
        c = db.get(Contest, contest_id)
        if c and c.start_time <= datetime.utcnow() <= c.end_time and user.role != "admin":
            return []
    if user.role != "admin":
        has_ac = db.scalar(
            select(Submission.id).where(
                Submission.user_id == user.id,
                Submission.problem_id == p.id,
                Submission.verdict == "AC",
            )
        )
        if not has_ac:
            raise HTTPException(403, "Bạn cần đạt AC bài này trước khi xem code mẫu chia sẻ.")

    rows = db.scalars(
        select(Submission)
        .where(
            Submission.problem_id == p.id,
            Submission.verdict == "AC",
            Submission.is_shared == True,
        )
        .order_by(Submission.execution_time_ms.asc(), Submission.id.desc())
        .limit(30)
    ).all()
    now = datetime.utcnow()
    out = []
    for s in rows:
        if s.contest_id:
            sc = db.get(Contest, s.contest_id)
            if sc and sc.end_time >= now and user.role != "admin":
                continue
        out.append({
            "id": s.id,
            "username": s.user.username if s.user else "?",
            "language": s.language,
            "execution_time_ms": s.execution_time_ms,
            "source_code": s.source_code,
            "created_at": s.created_at,
        })
    return out


@router.post("/{pid}/report")
def report_problem_issue(
    pid: str,
    body: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    from ..discord_notify import format_user_label, notify_discord

    p = _get(db, pid)
    reason = str((body or {}).get("reason") or "").strip()
    if not reason:
        raise HTTPException(400, "Vui lòng nhập nội dung báo lỗi.")
    notify_discord(
        f"🚩 Báo lỗi đề / test mẫu — [{p.code}] {p.title}",
        description=reason[:1000],
        color=0xEF4444,
        fields=[{"name": "Người báo", "value": format_user_label(user)}],
    )
    return {"status": "ok", "message": "Đã gửi báo lỗi tới Admin."}


@router.post("/check-duplicate")
def check_duplicate_problem(
    body: dict,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    import difflib

    title = str((body or {}).get("title") or "").strip().lower()
    stmt_md = str((body or {}).get("statement_md") or "").strip().lower()[:2000]
    all_probs = db.scalars(select(Problem)).all()
    matches = []
    for p in all_probs:
        t_sim = difflib.SequenceMatcher(None, title, (p.title or "").lower()).ratio() if title else 0.0
        s_sim = difflib.SequenceMatcher(None, stmt_md, (p.statement_md or "").lower()[:2000]).ratio() if stmt_md else 0.0
        score = max(t_sim, s_sim)
        if score >= 0.65:
            matches.append({"id": p.id, "code": p.code, "title": p.title, "similarity": round(score * 100, 1)})
    matches.sort(key=lambda x: -x["similarity"])
    return {"matches": matches[:5]}


@router.post("/ocr-image")
async def ocr_problem_image(
    file: UploadFile = File(...),
    _: User = Depends(require_admin),
):
    import base64
    import urllib.request
    from .. import config

    api_key = config.GROQ_API_KEY
    if not api_key:
        raise HTTPException(501, "Chưa cấu hình GROQ_API_KEY để tách đề từ ảnh.")

    raw = await file.read()
    b64 = base64.b64encode(raw).decode("ascii")
    mime = file.content_type or "image/png"
    payload = json.dumps({
        "model": "meta-llama/llama-4-scout-17b-16e-instruct",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Hãy trích xuất toàn bộ đề bài lập trình từ ảnh này sang Markdown chuẩn tiếng Việt kèm công thức toán LaTeX ($...$ hoặc $$...$$). Chỉ trả về nội dung Markdown.",
                    },
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            }
        ],
        "temperature": 0.2,
        "max_tokens": 2500,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "LVTOJ-OCR/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return {"markdown": data["choices"][0]["message"]["content"].strip()}
    except Exception as e:
        raise HTTPException(502, f"Lỗi OCR ảnh: {e}")


@router.get("/{problem_id}/difficulty-votes")
def get_difficulty_votes(
    problem_id: int,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    from ..models import ProblemDifficultyVote

    rows = (
        db.query(ProblemDifficultyVote)
        .filter(ProblemDifficultyVote.problem_id == problem_id)
        .all()
    )
    counts = {"easy": 0, "medium": 0, "hard": 0}
    my_vote = None
    for r in rows:
        if r.vote in counts:
            counts[r.vote] += 1
        if current_user and r.user_id == current_user.id:
            my_vote = r.vote
    total = sum(counts.values())
    return {"counts": counts, "total": total, "my_vote": my_vote}


@router.post("/{problem_id}/difficulty-votes")
def vote_difficulty(
    problem_id: int,
    payload: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from ..models import ProblemDifficultyVote, Submission

    vote = (payload or {}).get("vote")
    if vote not in ("easy", "medium", "hard"):
        raise HTTPException(400, "Mức độ không hợp lệ (easy, medium, hard)")

    problem = db.query(Problem).filter(Problem.id == problem_id).first()
    if not problem:
        raise HTTPException(404, "Không tìm thấy bài tập")

    if current_user.role != "admin":
        has_ac = (
            db.query(Submission)
            .filter(
                Submission.problem_id == problem_id,
                Submission.user_id == current_user.id,
                Submission.status == "AC",
            )
            .first()
        )
        if not has_ac:
            raise HTTPException(403, "Bạn cần AC bài này trước khi bình chọn độ khó")

    existing = (
        db.query(ProblemDifficultyVote)
        .filter(
            ProblemDifficultyVote.problem_id == problem_id,
            ProblemDifficultyVote.user_id == current_user.id,
        )
        .first()
    )
    if existing:
        existing.vote = vote
    else:
        db.add(
            ProblemDifficultyVote(
                problem_id=problem_id,
                user_id=current_user.id,
                vote=vote,
            )
        )
    db.commit()
    return get_difficulty_votes(problem_id, db, current_user)


_render_error_last_seen: dict[int, float] = {}


@router.post("/{pid}/render-error")
def report_client_render_error(
    pid: str,
    body: ClientRenderErrorReport,
    db: Session = Depends(get_db),
):
    """Lightweight throttled telemetry hook when frontend KaTeX isolates a rendering error.

    Queues a deduplicated background statement validation job (read-only/no-op if already queued).
    """
    import time

    p = _get(db, pid)
    now_mono = time.monotonic()
    last = _render_error_last_seen.get(p.id, 0.0)
    if now_mono - last < 60.0:
        return {"queued": False, "throttled": True}
    _render_error_last_seen[p.id] = now_mono
    job = enqueue_statement_validation_job(
        db,
        p.id,
        trigger="client_render_error",
        auto_repair=False,
        force=False,
    )
    return {"queued": bool(job), "job_id": job.id if job else None}




