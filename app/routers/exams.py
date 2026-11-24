"""Router for Exam Library (Thư viện đề thi - DMOJ / ClueOJ style)."""

from datetime import datetime
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from ..auth import get_optional_user, has_role_access, require_admin
from ..database import get_db
from ..models import Exam, ExamProblem, Problem, Submission, User
from ..schemas import (
    ExamCreate,
    ExamDetail,
    ExamListItem,
    ExamListResponse,
    ExamProblemItem,
    ExamUpdate,
)

router = APIRouter(prefix="/api/exams", tags=["exams"])

# Danh sách 63 tỉnh/thành phố trước sát nhập
VIETNAM_PROVINCES_63 = [
    "An Giang",
    "Bà Rịa - Vũng Tàu",
    "Bạc Liêu",
    "Bắc Giang",
    "Bắc Kạn",
    "Bắc Ninh",
    "Bến Tre",
    "Bình Định",
    "Bình Dương",
    "Bình Phước",
    "Bình Thuận",
    "Cà Mau",
    "Cần Thơ",
    "Cao Bằng",
    "Đà Nẵng",
    "Đắk Lắk",
    "Đắk Nông",
    "Điện Biên",
    "Đồng Nai",
    "Đồng Tháp",
    "Gia Lai",
    "Hà Giang",
    "Hà Nam",
    "Hà Nội",
    "Hà Tĩnh",
    "Hải Dương",
    "Hải Phòng",
    "Hậu Giang",
    "Hòa Bình",
    "Hưng Yên",
    "Khánh Hòa",
    "Kiên Giang",
    "Kon Tum",
    "Lai Châu",
    "Lâm Đồng",
    "Lạng Sơn",
    "Lào Cai",
    "Long An",
    "Nam Định",
    "Nghệ An",
    "Ninh Bình",
    "Ninh Thuận",
    "Phú Thọ",
    "Phú Yên",
    "Quảng Bình",
    "Quảng Nam",
    "Quảng Ngãi",
    "Quảng Ninh",
    "Quảng Trị",
    "Sóc Trăng",
    "Sơn La",
    "Tây Ninh",
    "Thái Bình",
    "Thái Nguyên",
    "Thanh Hóa",
    "Thừa Thiên Huế",
    "Tiền Giang",
    "Trà Vinh",
    "Tuyên Quang",
    "Vĩnh Long",
    "Vĩnh Phúc",
    "Yên Bái",
    "TP. Hồ Chí Minh",
]

EXAM_CATEGORIES = [
    "HSG THCS",
    "Tuyển sinh 10 Chuyên",
    "HSG THPT",
    "Duyên hải Bắc Bộ",
    "Đề xuất DHBB",
    "Trại hè Hùng Vương",
    "Đề xuất THHV",
    "Olympic 30/4",
    "Trại hè Phương Nam",
    "Tin học trẻ",
    "Chọn Đội tuyển",
    "Đề luyện Đội tuyển",
    "Thi thử HSGQG",
    "HSG Quốc gia",
    "Olympic SV",
    "ICPC",
    "EGOI",
    "Khác",
]


def _get_user_problem_scores(db: Session, user_id: int) -> Dict[int, Dict]:
    """Return map of problem_id -> { best_ratio: float, verdict: str } for user."""
    stmt = (
        select(
            Submission.problem_id,
            Submission.verdict,
            Submission.passed_tests,
            Submission.total_tests,
        )
        .where(Submission.user_id == user_id)
    )
    rows = db.execute(stmt).fetchall()
    scores: Dict[int, Dict] = {}
    for pid, verdict, passed, total in rows:
        ratio = 0.0
        if verdict == "AC":
            ratio = 1.0
        elif total and total > 0:
            ratio = max(0.0, min(1.0, float(passed or 0) / float(total)))

        if pid not in scores:
            scores[pid] = {"best_ratio": ratio, "verdict": verdict}
        else:
            if ratio > scores[pid]["best_ratio"]:
                scores[pid]["best_ratio"] = ratio
                scores[pid]["verdict"] = verdict
            elif scores[pid]["best_ratio"] == 1.0:
                pass
            elif verdict == "AC":
                scores[pid]["best_ratio"] = 1.0
                scores[pid]["verdict"] = "AC"
    return scores


@router.get("/meta/options")
def get_meta_options():
    """Returns dropdown filter options for exams library."""
    current_year = datetime.now().year
    years = [y for y in range(current_year + 1, 2011, -1)]
    return {
        "scopes": ["Toàn quốc", "Quốc tế"] + VIETNAM_PROVINCES_63,
        "categories": EXAM_CATEGORIES,
        "years": years,
    }


@router.get("", response_model=ExamListResponse)
def list_exams(
    keyword: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    scope: Optional[str] = Query(None),
    organizer: Optional[str] = Query(None),
    year: Optional[int] = Query(None),
    hide_completed: bool = Query(False),
    dt_lvt: bool = Query(False),
    include_all: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    stmt = (
        select(Exam)
        .options(
            joinedload(Exam.problems).joinedload(ExamProblem.problem)
        )
        .order_by(Exam.year.desc(), Exam.created_at.desc())
    )

    if dt_lvt:
        if not has_role_access(user, "H/S đội tuyển LVT"):
            raise HTTPException(403, "Bạn cần có role 'H/S đội tuyển LVT' để truy cập mục này.")
        stmt = stmt.where(Exam.allowed_role == "H/S đội tuyển LVT")
        if not user or user.role != "admin":
            stmt = stmt.where(Exam.is_public == True)
    else:
        if not user or user.role != "admin":
            stmt = stmt.where(Exam.is_public == True)
        if not (include_all and user and user.role == "admin"):
            stmt = stmt.where(or_(Exam.allowed_role == None, Exam.allowed_role == ""))

    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        stmt = stmt.where(
            or_(
                Exam.title.ilike(kw),
                Exam.code.ilike(kw),
                Exam.organizer.ilike(kw),
                Exam.description.ilike(kw),
            )
        )

    if category and category.strip() and category != "Tất cả":
        stmt = stmt.where(Exam.category == category.strip())

    if scope and scope.strip() and scope != "Tất cả":
        stmt = stmt.where(Exam.scope == scope.strip())

    if organizer and organizer.strip() and organizer != "Tất cả":
        stmt = stmt.where(Exam.organizer.ilike(f"%{organizer.strip()}%"))

    if year and year > 0:
        stmt = stmt.where(Exam.year == year)

    all_exams = db.scalars(stmt).unique().all()

    user_scores = _get_user_problem_scores(db, user.id) if user else {}

    exam_items: List[ExamListItem] = []
    for exam in all_exams:
        prob_count = len(exam.problems)
        total_pts = sum(ep.points for ep in exam.problems)
        user_sc = 0.0

        if user:
            for ep in exam.problems:
                st = user_scores.get(ep.problem_id)
                if st:
                    user_sc += st["best_ratio"] * ep.points

        progress = (user_sc / total_pts * 100.0) if total_pts > 0 else 0.0

        if hide_completed and user and total_pts > 0 and user_sc >= total_pts:
            continue

        exam_items.append(
            ExamListItem(
                id=exam.id,
                code=exam.code,
                title=exam.title,
                category=exam.category,
                scope=exam.scope,
                organizer=exam.organizer,
                year=exam.year,
                exam_date=exam.exam_date,
                description=exam.description or "",
                is_public=exam.is_public,
                allowed_role=getattr(exam, "allowed_role", None),
                problem_count=prob_count,
                total_points=round(total_pts, 2),
                user_score=round(user_sc, 2),
                user_progress=round(progress, 1),
                created_at=exam.created_at,
            )
        )

    total = len(exam_items)
    start_idx = (page - 1) * page_size
    paged = exam_items[start_idx : start_idx + page_size]
    total_pages = max(1, (total + page_size - 1) // page_size)

    return ExamListResponse(
        items=paged,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/{id_or_code}", response_model=ExamDetail)
def get_exam(
    id_or_code: str,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    stmt = (
        select(Exam)
        .options(
            joinedload(Exam.problems).joinedload(ExamProblem.problem)
        )
    )
    if id_or_code.isdigit():
        stmt = stmt.where(Exam.id == int(id_or_code))
    else:
        stmt = stmt.where(Exam.code == id_or_code)

    exam = db.scalars(stmt).unique().first()
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi này.")

    if not exam.is_public and (not user or user.role != "admin"):
        raise HTTPException(status_code=403, detail="Đề thi này chưa được công khai.")

    exam_role = getattr(exam, "allowed_role", None)
    if exam_role and not has_role_access(user, exam_role):
        raise HTTPException(status_code=403, detail=f"Đề thi này chỉ dành cho role '{exam_role}'.")

    user_scores = _get_user_problem_scores(db, user.id) if user else {}

    prob_items: List[ExamProblemItem] = []
    total_pts = 0.0
    user_total_sc = 0.0

    for ep in exam.problems:
        prob = ep.problem
        pts = ep.points if ep.points is not None else (prob.points or 10.0)
        total_pts += pts

        u_sc = 0.0
        u_prog = 0.0
        u_verdict = None

        if user and prob.id in user_scores:
            info = user_scores[prob.id]
            u_sc = round(info["best_ratio"] * pts, 2)
            u_prog = round(info["best_ratio"] * 100.0, 1)
            u_verdict = info["verdict"]
            user_total_sc += u_sc

        prob_items.append(
            ExamProblemItem(
                problem_id=prob.id,
                code=prob.code,
                title=prob.title,
                points=round(pts, 2),
                order_index=ep.order_index,
                user_score=u_sc,
                user_progress=u_prog,
                user_verdict=u_verdict,
            )
        )

    prob_items.sort(key=lambda x: x.order_index)
    overall_progress = (user_total_sc / total_pts * 100.0) if total_pts > 0 else 0.0

    return ExamDetail(
        id=exam.id,
        code=exam.code,
        title=exam.title,
        category=exam.category,
        scope=exam.scope,
        organizer=exam.organizer,
        year=exam.year,
        exam_date=exam.exam_date,
        description=exam.description or "",
        is_public=exam.is_public,
        allowed_role=getattr(exam, "allowed_role", None),
        total_points=round(total_pts, 2),
        user_score=round(user_total_sc, 2),
        user_progress=round(overall_progress, 1),
        created_at=exam.created_at,
        problems=prob_items,
    )


@router.post("", response_model=ExamDetail)
def create_exam(
    data: ExamCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    code = data.code.strip()
    exam = db.scalar(select(Exam).where(Exam.code == code))
    if not exam:
        exam = Exam(
            code=code,
            title=data.title.strip(),
            category=data.category.strip(),
            scope=data.scope.strip(),
            organizer=data.organizer.strip(),
            year=data.year,
            exam_date=data.exam_date.strip() if data.exam_date else None,
            description=data.description or "",
            is_public=data.is_public,
            allowed_role=(data.allowed_role or None),
        )
        db.add(exam)
        db.flush()
    else:
        exam.title = data.title.strip()
        exam.category = data.category.strip()
        exam.scope = data.scope.strip()
        exam.organizer = data.organizer.strip()
        exam.year = data.year
        if data.exam_date is not None:
            exam.exam_date = data.exam_date.strip() if data.exam_date else None
        if data.description is not None:
            exam.description = data.description or ""
        exam.is_public = data.is_public
        exam.allowed_role = data.allowed_role or None
        # Clear existing problems to refresh linkage
        db.query(ExamProblem).filter(ExamProblem.exam_id == exam.id).delete()

    for idx, p_in in enumerate(data.problems):
        prob = db.get(Problem, p_in.problem_id)
        if not prob:
            continue
        if data.is_public:
            prob.is_public = True
        if exam.allowed_role:
            prob.allowed_role = exam.allowed_role
        ep = ExamProblem(
            exam_id=exam.id,
            problem_id=p_in.problem_id,
            points=p_in.points,
            order_index=p_in.order_index if p_in.order_index is not None else idx,
        )
        db.add(ep)

    db.commit()
    db.refresh(exam)
    return get_exam(str(exam.id), db=db, user=admin)


@router.put("/{exam_id}", response_model=ExamDetail)
def update_exam(
    exam_id: int,
    data: ExamUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    exam = db.get(Exam, exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi.")

    if data.code is not None and data.code.strip() != exam.code:
        new_code = data.code.strip()
        existing = db.scalar(select(Exam).where(Exam.code == new_code, Exam.id != exam_id))
        if existing:
            raise HTTPException(status_code=400, detail=f"Mã đề thi '{new_code}' đã tồn tại.")
        exam.code = new_code

    if data.title is not None:
        exam.title = data.title.strip()
    if data.category is not None:
        exam.category = data.category.strip()
    if data.scope is not None:
        exam.scope = data.scope.strip()
    if data.organizer is not None:
        exam.organizer = data.organizer.strip()
    if data.year is not None:
        exam.year = data.year
    if data.exam_date is not None:
        exam.exam_date = data.exam_date.strip() if data.exam_date else None
    if data.description is not None:
        exam.description = data.description
    if data.is_public is not None:
        exam.is_public = data.is_public
    if "allowed_role" in data.model_fields_set:
        exam.allowed_role = data.allowed_role or None

    if data.problems is not None:
        # Clear existing problems and re-add
        db.query(ExamProblem).filter(ExamProblem.exam_id == exam.id).delete()
        for idx, p_in in enumerate(data.problems):
            prob = db.get(Problem, p_in.problem_id)
            if not prob:
                continue
            if exam.is_public:
                prob.is_public = True
            if exam.allowed_role:
                prob.allowed_role = exam.allowed_role
            ep = ExamProblem(
                exam_id=exam.id,
                problem_id=p_in.problem_id,
                points=p_in.points,
                order_index=p_in.order_index if p_in.order_index is not None else idx,
            )
            db.add(ep)
    elif "allowed_role" in data.model_fields_set and exam.allowed_role:
        for ep in exam.problems:
            if ep.problem:
                ep.problem.allowed_role = exam.allowed_role

    db.commit()
    db.refresh(exam)
    return get_exam(str(exam.id), db=db, user=admin)


@router.delete("/{exam_id}")
def delete_exam(
    exam_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    exam = db.get(Exam, exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi.")
    db.delete(exam)
    db.commit()
    return {"ok": True, "message": f"Đã xóa đề thi '{exam.title}' thành công."}


@router.get("/{exam_id}/export-docx")
def export_exam_docx(
    exam_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    from ..export_service import build_problems_docx

    exam = db.get(Exam, exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi.")
    probs = [ep.problem for ep in exam.problems if ep.problem]
    content = build_problems_docx(probs, doc_title=exam.title)
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{exam.code or exam.id}.docx"'},
    )


@router.get("/{exam_id}/export-themis")
def export_exam_themis(
    exam_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    from ..export_service import build_themis_zip

    exam = db.get(Exam, exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi.")
    probs = [ep.problem for ep in exam.problems if ep.problem]
    content = build_themis_zip(probs)
    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{exam.code or exam.id}-themis.zip"'},
    )


@router.post("/{exam_id}/to-contest")
def convert_exam_to_contest(
    exam_id: int,
    body: Optional[dict] = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    from datetime import datetime, timedelta, timezone
    from ..auth import hash_password
    from ..models import Contest, ContestProblem

    exam = db.get(Exam, exam_id)
    if not exam:
        raise HTTPException(status_code=404, detail="Không tìm thấy đề thi.")

    payload = body or {}
    duration_min = int(payload.get("duration_minutes") or 180)
    pwd = str(payload.get("password") or "").strip()
    
    start_time_raw = payload.get("start_time")
    if start_time_raw:
        try:
            st = datetime.fromisoformat(str(start_time_raw).replace("Z", "+00:00"))
            if st.tzinfo is not None:
                start_time = st.astimezone(timezone.utc).replace(tzinfo=None)
            else:
                start_time = st
        except Exception:
            start_time = datetime.utcnow()
    else:
        start_time = datetime.utcnow()

    contest = Contest(
        code=f"{exam.code}-C"[:32],
        title=str(payload.get("title") or f"Kỳ thi: {exam.title}")[:200],
        description=exam.description or f"Chuyển từ đề thi {exam.title}",
        start_time=start_time,
        end_time=start_time + timedelta(minutes=max(10, duration_min)),
        password_hash=hash_password(pwd) if pwd else None,
        is_public=bool(payload.get("is_public", exam.is_public)),
        allowed_role=exam.allowed_role,
    )
    db.add(contest)
    db.flush()

    for idx, ep in enumerate(exam.problems):
        db.add(
            ContestProblem(
                contest_id=contest.id,
                problem_id=ep.problem_id,
                points=ep.points or 100.0,
                order_index=ep.order_index if ep.order_index is not None else idx,
            )
        )
    db.commit()
    db.refresh(contest)
    return {"id": contest.id, "code": contest.code, "title": contest.title}
