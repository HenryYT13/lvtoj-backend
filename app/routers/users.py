from datetime import datetime, timedelta
import csv
import io
import json
import secrets
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..auth import (
    get_current_user,
    get_dt_lvt_locked_problem_ids,
    get_optional_user,
    has_role_access,
    hash_password,
    require_admin,
    verify_password,
)
from ..notify_service import push_notification
from ..badge_service import award_badge, evaluate_and_award_badges
from ..database import get_db
from ..models import (
    Comment,
    ConsentRecord,
    PrivacyRequest,
    Problem,
    ProblemBookmark,
    ProblemNote,
    PushSubscription,
    Submission,
    User,
    UserBadge,
    UserSession,
)
from ..moderation_service import moderate_content
from ..schemas import (
    ConsentRecordOut,
    DeleteAccountRequest,
    PrivacyRequestAdminUpdate,
    PrivacyRequestCreate,
    PrivacyRequestOut,
    UserAboutUpdate,
    UserAvatarUpdate,
    UserOut,
    UserPrivacyUpdate,
    UserProfileOut,
    UserProfileUpdate,
    UserPublicListItem,
    UserSolvedProblem,
    UserTempLockRequest,
    UserUpdate,
)

router = APIRouter(prefix="/api/users", tags=["users"])


@router.get("/directory", response_model=List[UserPublicListItem])
def list_public_users(db: Session = Depends(get_db)):
    """Public directory of active, approved members (no sensitive PII, respects public_profile)."""
    users = db.scalars(
        select(User)
        .where(
            User.is_approved == True,
            User.is_banned == False,
            User.role != "banned",
            User.public_profile == True,
            User.processing_restricted == False,
        )
        .order_by(User.id.asc())
    ).all()

    solved_rows = db.execute(
        select(Submission.user_id, func.count(func.distinct(Submission.problem_id)))
        .where(Submission.verdict == "AC")
        .group_by(Submission.user_id)
    ).all()
    solved_map = {uid: int(cnt) for uid, cnt in solved_rows}

    total_rows = db.execute(
        select(Submission.user_id, func.count(Submission.id))
        .group_by(Submission.user_id)
    ).all()
    total_map = {uid: int(cnt) for uid, cnt in total_rows}

    items = [
        UserPublicListItem(
            id=u.id,
            username=u.username,
            display_name=getattr(u, "display_name", None),
            avatar_url=getattr(u, "avatar_url", None),
            role=u.role,
            team_role=getattr(u, "team_role", "Khác") or "Khác",
            solved_count=solved_map.get(u.id, 0),
            total_submissions=total_map.get(u.id, 0),
            created_at=u.created_at,
        )
        for u in users
    ]
    items.sort(key=lambda x: (-x.solved_count, x.username.lower()))
    return items


@router.get("/profile/{username}", response_model=UserProfileOut)
def get_user_profile(
    username: str,
    db: Session = Depends(get_db),
    viewer: Optional[User] = Depends(get_optional_user),
):
    u = db.scalar(select(User).where(User.username == username))
    if not u:
        raise HTTPException(404, "Không tìm thấy người dùng")
    is_owner_or_admin = viewer is not None and (viewer.id == u.id or viewer.role == "admin")
    if (not getattr(u, "public_profile", True) or getattr(u, "processing_restricted", False)) and not is_owner_or_admin:
        raise HTTPException(403, "Hồ sơ này đang ở chế độ riêng tư để bảo vệ quyền riêng tư người dùng.")

    locked_pids = get_dt_lvt_locked_problem_ids(db)
    can_view_locked = has_role_access(viewer, "H/S đội tuyển LVT")

    sub_stmt = select(Submission).where(Submission.user_id == u.id)
    if locked_pids and not can_view_locked:
        sub_stmt = sub_stmt.where(Submission.problem_id.notin_(locked_pids))

    subs = db.scalars(sub_stmt).all()
    total_subs = len(subs)
    ac_subs = sum(1 for s in subs if s.verdict == "AC")
    solved_pids = list({s.problem_id for s in subs if s.verdict == "AC"})

    solved_problems: List[UserSolvedProblem] = []
    solved_set = set(solved_pids)
    if solved_pids:
        probs = db.scalars(select(Problem).where(Problem.id.in_(solved_pids)).order_by(Problem.code)).all()
        solved_problems = [
            UserSolvedProblem(id=p.id, code=p.code, title=p.title, difficulty=p.difficulty)
            for p in probs
        ]

    # Compute topic & difficulty stats across accessible problems
    prob_stmt = select(Problem).where(Problem.is_public == True)
    if locked_pids and not can_view_locked:
        prob_stmt = prob_stmt.where(Problem.id.notin_(locked_pids))
    all_probs = db.scalars(prob_stmt).all()

    diff_stats = {
        "easy": {"solved": 0, "total": 0},
        "medium": {"solved": 0, "total": 0},
        "hard": {"solved": 0, "total": 0},
    }
    tag_map = {}
    for p in all_probs:
        d_key = p.difficulty if p.difficulty in diff_stats else "easy"
        diff_stats[d_key]["total"] += 1
        is_solved = p.id in solved_set
        if is_solved:
            diff_stats[d_key]["solved"] += 1
        raw_tags = [t.strip() for t in (p.tags or "").split(",") if t.strip()]
        for tg in raw_tags:
            # Skip pure year tags like 2025, 2026
            if tg.isdigit() and len(tg) == 4:
                continue
            if tg not in tag_map:
                tag_map[tg] = {"tag": tg, "solved": 0, "total": 0}
            tag_map[tg]["total"] += 1
            if is_solved:
                tag_map[tg]["solved"] += 1

    topic_stats = sorted(tag_map.values(), key=lambda x: (-x["solved"], -x["total"], x["tag"]))[:16]

    # Compute Streak & 365-day Activity Heatmap (UTC+7)
    day_counts = {}
    ac_days = set()
    for s in subs:
        if not s.created_at:
            continue
        local_day = (s.created_at + timedelta(hours=7)).date()
        d_str = local_day.isoformat()
        if d_str not in day_counts:
            day_counts[d_str] = {"date": d_str, "count": 0, "ac": 0}
        day_counts[d_str]["count"] += 1
        if s.verdict == "AC":
            day_counts[d_str]["ac"] += 1
            ac_days.add(local_day)

    today_vn = (datetime.utcnow() + timedelta(hours=7)).date()
    current_streak = 0
    check_day = today_vn if today_vn in ac_days else (today_vn - timedelta(days=1))
    while check_day in ac_days:
        current_streak += 1
        check_day -= timedelta(days=1)

    longest_streak = 0
    if ac_days:
        sorted_days = sorted(ac_days)
        run = 1
        longest_streak = 1
        for i in range(1, len(sorted_days)):
            if (sorted_days[i] - sorted_days[i - 1]).days == 1:
                run += 1
                if run > longest_streak:
                    longest_streak = run
            else:
                run = 1

    start_heat = today_vn - timedelta(days=181)  # ~26 weeks (6 months)
    activity_heatmap = []
    for offset in range(182):
        d = start_heat + timedelta(days=offset)
        ds = d.isoformat()
        entry = day_counts.get(ds) or {"date": ds, "count": 0, "ac": 0}
        activity_heatmap.append(entry)

    can_see_pending = viewer is not None and (viewer.id == u.id or viewer.role == "admin")
    try:
        evaluate_and_award_badges(db, u.id, streak_days=current_streak)
    except Exception:
        pass

    user_badges = db.scalars(
        select(UserBadge).where(UserBadge.user_id == u.id).order_by(UserBadge.awarded_at.desc())
    ).all()
    badges_out = [
        {
            "key": b.badge_key,
            "icon": b.icon,
            "title": b.title,
            "description": b.description,
            "awarded_at": b.awarded_at.isoformat() if b.awarded_at else None,
        }
        for b in user_badges
    ]

    fav_problems: List[UserSolvedProblem] = []
    fav_query = (
        select(Problem, ProblemBookmark.is_public)
        .join(ProblemBookmark, ProblemBookmark.problem_id == Problem.id)
        .where(ProblemBookmark.user_id == u.id)
        .order_by(Problem.code)
    )
    if viewer is None or viewer.id != u.id:
        fav_query = fav_query.where(ProblemBookmark.is_public == True)

    fav_results = db.execute(fav_query).all()
    fav_problems = [
        UserSolvedProblem(
            id=p.id,
            code=p.code,
            title=p.title,
            difficulty=p.difficulty,
            is_public=bool(is_pub),
        )
        for p, is_pub in fav_results
    ]
    is_pub_fav = bool(getattr(u, "public_favourites", False)) or any(p.is_public for p in fav_problems)

    return UserProfileOut(
        id=u.id,
        username=u.username,
        display_name=getattr(u, "display_name", None),
        pending_username=getattr(u, "pending_username", None) if can_see_pending else None,
        role=u.role,
        team_role=getattr(u, "team_role", "Khác") or "Khác",
        about_me=getattr(u, "about_me", "") or "",
        avatar_url=getattr(u, "avatar_url", None),
        pending_avatar_url=getattr(u, "pending_avatar_url", None) if can_see_pending else None,
        created_at=u.created_at,
        solved_count=len(solved_problems),
        total_submissions=total_subs,
        ac_submissions=ac_subs,
        solved_problems=solved_problems,
        topic_stats=topic_stats,
        difficulty_stats=diff_stats,
        current_streak=current_streak,
        longest_streak=longest_streak,
        activity_heatmap=activity_heatmap,
        public_favourites=is_pub_fav,
        favourite_problems=fav_problems,
        badges=badges_out,
    )


@router.patch("/me/about", response_model=UserOut)
def update_my_about(
    body: UserAboutUpdate,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
):
    current.about_me = body.about_me or ""
    db.commit()
    db.refresh(current)
    return current


@router.patch("/me/avatar", response_model=UserOut)
def update_my_avatar(
    body: UserAvatarUpdate,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
):
    import re
    val = (body.avatar_url or "").strip()
    if not val:
        current.avatar_url = None
        current.pending_avatar_url = None
    else:
        if not re.match(r"^data:image/(png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+$", val, re.I):
            raise HTTPException(400, "Định dạng ảnh không hợp lệ (chỉ hỗ trợ PNG, JPEG, WEBP, GIF).")
        if current.role == "admin":
            current.avatar_url = val
            current.pending_avatar_url = None
        else:
            current.pending_avatar_url = val
    db.commit()
    db.refresh(current)
    return current


@router.post("/{uid}/approve-avatar", response_model=UserOut)
def approve_avatar_change(uid: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    if not getattr(u, "pending_avatar_url", None):
        raise HTTPException(400, "Người dùng này không có ảnh đại diện chờ duyệt")
    u.avatar_url = u.pending_avatar_url
    u.pending_avatar_url = None
    db.commit()
    db.refresh(u)
    push_notification(db, u.id, "🖼️ Ảnh đại diện đã được duyệt", "Ảnh đại diện mới của bạn đã được Admin phê duyệt.", kind="approval", link="/profile")
    return u


@router.post("/{uid}/reject-avatar", response_model=UserOut)
def reject_avatar_change(uid: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    u.pending_avatar_url = None
    db.commit()
    db.refresh(u)
    push_notification(db, u.id, "❌ Ảnh đại diện bị từ chối", "Yêu cầu đổi ảnh đại diện của bạn không được Admin phê duyệt.", kind="approval", link="/profile")
    return u


@router.patch("/me/profile", response_model=UserOut)
def update_my_profile(
    body: UserProfileUpdate,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
):
    if body.display_name is not None:
        dn = body.display_name.strip()
        if current.role == "admin":
            current.display_name = dn or None
            current.pending_display_name = None
        elif (dn or None) != current.display_name:
            current.pending_display_name = dn or None
        else:
            current.pending_display_name = None

    if body.public_favourites is not None:
        current.public_favourites = bool(body.public_favourites)

    if body.new_username is not None:
        new_u = body.new_username.strip()
        if new_u != current.username:
            existing = db.scalar(select(User).where(User.username == new_u, User.id != current.id))
            if existing:
                raise HTTPException(400, f"Username '{new_u}' đã tồn tại")
            pending_existing = db.scalar(select(User).where(User.pending_username == new_u, User.id != current.id))
            if pending_existing:
                raise HTTPException(400, f"Username '{new_u}' đang được người khác yêu cầu")
            if current.role == "admin":
                current.username = new_u
                current.pending_username = None
            else:
                current.pending_username = new_u

    db.commit()
    db.refresh(current)
    return current


@router.patch("/me/favourites/{problem_id}/public")
def toggle_favourite_public(
    problem_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    bm = db.scalar(
        select(ProblemBookmark).where(
            ProblemBookmark.user_id == user.id,
            ProblemBookmark.problem_id == problem_id,
        )
    )
    if not bm:
        raise HTTPException(status_code=404, detail="Bài tập chưa được lưu vào danh sách yêu thích")
    bm.is_public = not bool(getattr(bm, "is_public", False))
    db.commit()
    return {"status": "ok", "problem_id": problem_id, "is_public": bm.is_public}


@router.post("/{uid}/approve-username", response_model=UserOut)
def approve_username_change(uid: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    if not u.pending_username and not u.pending_display_name:
        raise HTTPException(400, "Người dùng này không có yêu cầu đổi tên nào")
    if u.pending_username:
        existing = db.scalar(select(User).where(User.username == u.pending_username, User.id != u.id))
        if existing:
            raise HTTPException(400, f"Username '{u.pending_username}' đã được sử dụng")
        u.username = u.pending_username
        u.pending_username = None
    if u.pending_display_name:
        u.display_name = u.pending_display_name
        u.pending_display_name = None
    db.commit()
    db.refresh(u)
    push_notification(db, u.id, "✅ Tên đăng nhập đã được duyệt", f"Tên đăng nhập mới của bạn là {u.username}.", kind="approval", link="/profile")
    return u


@router.post("/{uid}/reject-username", response_model=UserOut)
def reject_username_change(uid: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    u.pending_username = None
    u.pending_display_name = None
    db.commit()
    db.refresh(u)
    push_notification(db, u.id, "❌ Yêu cầu đổi username bị từ chối", "Yêu cầu đổi tên đăng nhập của bạn không được Admin phê duyệt.", kind="approval", link="/profile")
    return u


@router.post("/{uid}/badges")
def admin_award_badge(
    uid: int,
    body: dict,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    title = str((body or {}).get("title") or "").strip()
    if not title:
        raise HTTPException(400, "Thiếu tên huy hiệu")
    icon = str((body or {}).get("icon") or "🏅").strip()
    desc = str((body or {}).get("description") or "Huy hiệu do Admin trao tặng.").strip()
    key = str((body or {}).get("key") or f"custom_{title.lower().replace(' ', '_')[:32]}").strip()
    awarded = award_badge(db, u.id, key, icon, title, desc)
    return {"status": "ok", "newly_awarded": awarded}


@router.get("/me/templates")
def get_my_templates(user: User = Depends(get_current_user)):
    raw = getattr(user, "custom_templates", None)
    try:
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


@router.put("/me/templates")
def save_my_templates(
    body: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    cleaned = {str(k)[:16]: str(v)[:50000] for k, v in (body or {}).items() if isinstance(v, str)}
    user.custom_templates = json.dumps(cleaned, ensure_ascii=False)
    db.commit()
    return cleaned


@router.post("/{uid}/mute-comments")
def mute_user_comments(
    uid: int,
    body: dict,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    hours = float((body or {}).get("hours", 24))
    if hours <= 0:
        u.comment_muted_until = None
    else:
        u.comment_muted_until = datetime.utcnow() + timedelta(hours=hours)
    db.commit()
    return {"status": "ok", "comment_muted_until": u.comment_muted_until}


@router.post("/bulk-import")
async def bulk_import_users(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    raw = (await file.read()).decode("utf-8-sig", errors="ignore")
    reader = csv.reader(io.StringIO(raw))
    created = []
    skipped = []
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"

    for row in reader:
        if not row:
            continue
        uname = row[0].strip()
        if not uname or uname.lower() in ("username", "tên đăng nhập", "ma_sv"):
            continue
        if db.scalar(select(User.id).where(User.username == uname)):
            skipped.append(uname)
            continue
        dname = row[1].strip()[:64] if len(row) > 1 and row[1].strip() else None
        trole = row[2].strip()[:64] if len(row) > 2 and row[2].strip() else "Khác"
        pwd = "".join(secrets.choice(alphabet) for _ in range(12))
        u = User(
            username=uname[:32],
            display_name=dname,
            password_hash=hash_password(pwd),
            role="student",
            team_role=trole,
            is_approved=True,
            is_banned=False,
            must_change_password=True,
        )
        db.add(u)
        created.append({"username": u.username, "display_name": dname or "", "team_role": trole, "password": pwd})

    db.commit()
    return {"created": created, "skipped": skipped}


@router.get("", response_model=List[UserOut])
def list_users(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return db.scalars(select(User).order_by(User.is_approved.asc(), User.id.desc())).all()


@router.patch("/{uid}", response_model=UserOut)
def update_user(uid: int, body: UserUpdate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    if body.role and u.id == admin.id and body.role != "admin":
        raise HTTPException(400, "You cannot demote yourself")
    if body.role:
        u.role = body.role
        if body.role == "banned":
            u.is_banned = True
        elif body.role in ["student", "admin"]:
            u.is_banned = False
    if body.team_role is not None:
        u.team_role = body.team_role
    if body.is_approved is not None:
        u.is_approved = body.is_approved
    if body.is_banned is not None:
        if u.id == admin.id and body.is_banned:
            raise HTTPException(400, "You cannot ban yourself")
        u.is_banned = body.is_banned
        if body.is_banned:
            u.role = "banned"
    if body.lock_hours is not None:
        if u.id == admin.id and body.lock_hours > 0:
            raise HTTPException(400, "You cannot lock yourself")
        u.locked_until = datetime.utcnow() + timedelta(hours=body.lock_hours) if body.lock_hours > 0 else None
    elif "locked_until" in body.model_fields_set:
        u.locked_until = body.locked_until
    if body.about_me is not None:
        u.about_me = body.about_me
    if body.password:
        u.password_hash = hash_password(body.password)
        if u.id != admin.id:
            u.must_change_password = True
    db.commit()
    db.refresh(u)
    return u


@router.post("/{uid}/reset-password")
def admin_reset_password(uid: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    import secrets
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%"
    temp_pwd = "".join(secrets.choice(alphabet) for _ in range(32))
    u.password_hash = hash_password(temp_pwd)
    if u.id != admin.id:
        u.must_change_password = True
    db.commit()
    return {
        "username": u.username,
        "temporary_password": temp_pwd,
        "must_change_password": bool(u.must_change_password),
    }


@router.post("/{uid}/approve", response_model=UserOut)
def approve_user(uid: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    u.is_approved = True
    db.commit()
    db.refresh(u)
    push_notification(db, u.id, "🎉 Tài khoản đã được duyệt", "Chào mừng bạn đến với LVTOJ! Tài khoản của bạn đã được kích hoạt.", kind="approval", link="/problems")
    return u


@router.post("/{uid}/temp-lock", response_model=UserOut)
def temp_lock_user(
    uid: int,
    body: UserTempLockRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    if uid == admin.id and body.hours > 0:
        raise HTTPException(400, "You cannot lock yourself")
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    u.locked_until = datetime.utcnow() + timedelta(hours=body.hours) if body.hours > 0 else None
    db.commit()
    db.refresh(u)
    return u


@router.post("/{uid}/ban", response_model=UserOut)
def ban_user(uid: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    if uid == admin.id:
        raise HTTPException(400, "You cannot ban yourself")
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    u.is_banned = True
    u.role = "banned"
    db.commit()
    return u


@router.post("/{uid}/unban", response_model=UserOut)
def unban_user(uid: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    u.is_banned = False
    u.role = "student"
    db.commit()
    return u


@router.post("/scan-violations")
def scan_users_violations(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    """Review usernames to report suspicious accounts for manual Admin review (No auto-ban)."""
    users = db.scalars(select(User).where(User.id != admin.id)).all()
    results = []
    for u in users:
        is_clean, reason = moderate_content(u.username, content_type="tên đăng nhập")
        if not is_clean:
            results.append({"id": u.id, "username": u.username, "flagged": True, "reason": reason})
        else:
            results.append({"id": u.id, "username": u.username, "flagged": False, "reason": "Hợp lệ"})
    return {
        "scanned_count": len(users),
        "flagged_count": sum(1 for r in results if r["flagged"]),
        "results": results,
    }


# =========================================================================
# Data Subject Rights, Privacy Controls, Guardian Requests & Account Deletion
# =========================================================================


@router.get("/me/consents", response_model=List[ConsentRecordOut])
def get_my_consents(db: Session = Depends(get_db), current: User = Depends(get_current_user)):
    return db.scalars(
        select(ConsentRecord).where(ConsentRecord.user_id == current.id).order_by(ConsentRecord.created_at.desc())
    ).all()


@router.patch("/me/privacy", response_model=UserOut)
def update_my_privacy(
    body: UserPrivacyUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
):
    ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else ""))[:64]
    if body.age_band is not None:
        current.age_band = body.age_band
        if body.age_band == "under_16" and body.public_profile is None:
            current.public_profile = False
    if body.guardian_acknowledged is not None:
        current.guardian_acknowledged = bool(body.guardian_acknowledged)
        db.add(
            ConsentRecord(
                user_id=current.id,
                purpose="guardian_acknowledgment",
                policy_version=current.privacy_policy_version or "2026-12-06",
                granted=bool(body.guardian_acknowledged),
                method="settings_toggle",
                age_band_at_time=current.age_band or "unknown",
                ip_address=ip,
            )
        )
    if body.public_profile is not None:
        current.public_profile = bool(body.public_profile)
        db.add(
            ConsentRecord(
                user_id=current.id,
                purpose="public_profile",
                policy_version=current.privacy_policy_version or "2026-12-06",
                granted=bool(body.public_profile),
                method="settings_toggle",
                age_band_at_time=current.age_band or "unknown",
                ip_address=ip,
            )
        )
    if body.public_favourites is not None:
        current.public_favourites = bool(body.public_favourites)
        db.add(
            ConsentRecord(
                user_id=current.id,
                purpose="public_favourites",
                policy_version=current.privacy_policy_version or "2026-12-06",
                granted=bool(body.public_favourites),
                method="settings_toggle",
                age_band_at_time=current.age_band or "unknown",
                ip_address=ip,
            )
        )
    if body.processing_restricted is not None:
        current.processing_restricted = bool(body.processing_restricted)
        if current.processing_restricted:
            current.public_profile = False
    db.commit()
    db.refresh(current)
    return current


@router.get("/me/data-export")
def export_my_data(db: Session = Depends(get_db), current: User = Depends(get_current_user)):
    """Export personal and educational data belonging to the authenticated user (Law 91/2025/QH15)."""
    subs = db.scalars(select(Submission).where(Submission.user_id == current.id).order_by(Submission.id.desc())).all()
    notes = db.scalars(select(ProblemNote).where(ProblemNote.user_id == current.id)).all()
    bookmarks = db.scalars(select(ProblemBookmark).where(ProblemBookmark.user_id == current.id)).all()
    comments = db.scalars(select(Comment).where(Comment.user_id == current.id)).all()
    consents = db.scalars(select(ConsentRecord).where(ConsentRecord.user_id == current.id)).all()
    reqs = db.scalars(select(PrivacyRequest).where(PrivacyRequest.user_id == current.id)).all()
    badges = db.scalars(select(UserBadge).where(UserBadge.user_id == current.id)).all()

    payload = {
        "exported_at": datetime.utcnow().isoformat() + "Z",
        "account": {
            "id": current.id,
            "username": current.username,
            "display_name": current.display_name,
            "role": current.role,
            "team_role": current.team_role,
            "age_band": getattr(current, "age_band", "unknown"),
            "public_profile": bool(getattr(current, "public_profile", True)),
            "guardian_acknowledged": bool(getattr(current, "guardian_acknowledged", False)),
            "processing_restricted": bool(getattr(current, "processing_restricted", False)),
            "privacy_policy_version": getattr(current, "privacy_policy_version", None),
            "terms_version": getattr(current, "terms_version", None),
            "google_email": current.google_email,
            "zalo_chat_id_masked": current.zalo_chat_id_masked,
            "two_factor_enabled": bool(current.two_factor_enabled),
            "about_me": current.about_me,
            "created_at": current.created_at.isoformat() if current.created_at else None,
        },
        "consent_records": [
            {
                "purpose": c.purpose,
                "policy_version": c.policy_version,
                "granted": c.granted,
                "method": c.method,
                "age_band_at_time": c.age_band_at_time,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            }
            for c in consents
        ],
        "privacy_requests": [
            {
                "id": r.id,
                "request_type": r.request_type,
                "requester_role": r.requester_role,
                "status": r.status,
                "details": r.details,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "resolved_at": r.resolved_at.isoformat() if r.resolved_at else None,
            }
            for r in reqs
        ],
        "submissions": [
            {
                "id": s.id,
                "problem_id": s.problem_id,
                "contest_id": s.contest_id,
                "language": s.language,
                "verdict": s.verdict,
                "verdict_source": s.verdict_source,
                "score": s.score,
                "execution_time_ms": s.execution_time_ms,
                "is_shared": bool(s.is_shared),
                "source_code": s.source_code,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in subs
        ],
        "notes": [{"problem_id": n.problem_id, "content": n.content} for n in notes],
        "bookmarks": [{"problem_id": b.problem_id, "is_public": bool(b.is_public)} for b in bookmarks],
        "comments": [{"id": cm.id, "problem_id": cm.problem_id, "content": cm.content, "created_at": cm.created_at.isoformat() if cm.created_at else None} for cm in comments],
        "badges": [{"key": bg.badge_key, "title": bg.title, "awarded_at": bg.awarded_at.isoformat() if bg.awarded_at else None} for bg in badges],
    }
    return Response(
        content=json.dumps(payload, ensure_ascii=False, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="lvtoj-data-export-{current.username}.json"'},
    )


@router.get("/me/privacy-requests", response_model=List[PrivacyRequestOut])
def list_my_privacy_requests(db: Session = Depends(get_db), current: User = Depends(get_current_user)):
    return db.scalars(
        select(PrivacyRequest).where(PrivacyRequest.user_id == current.id).order_by(PrivacyRequest.created_at.desc())
    ).all()


@router.post("/me/privacy-requests", response_model=PrivacyRequestOut, status_code=201)
def create_my_privacy_request(
    body: PrivacyRequestCreate,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
):
    existing_open = db.scalar(
        select(PrivacyRequest).where(
            PrivacyRequest.user_id == current.id,
            PrivacyRequest.request_type == body.request_type,
            PrivacyRequest.status.in_(["pending", "in_progress"]),
        )
    )
    if existing_open:
        raise HTTPException(409, "Bạn đã có một yêu cầu cùng loại đang chờ xử lý.")

    req = PrivacyRequest(
        user_id=current.id,
        username_snapshot=current.username,
        request_type=body.request_type,
        requester_role=body.requester_role,
        guardian_contact=(body.guardian_contact or "").strip() or None,
        details=(body.details or "").strip(),
        status="pending",
    )
    if body.request_type in ("stop_processing", "withdraw_consent"):
        current.processing_restricted = True
        current.public_profile = False
        db.add(
            ConsentRecord(
                user_id=current.id,
                purpose="privacy_policy",
                policy_version=current.privacy_policy_version or "2026-12-06",
                granted=False,
                method="guardian_request" if body.requester_role == "guardian" else "settings_toggle",
                age_band_at_time=current.age_band or "unknown",
                ip_address="",
            )
        )
    db.add(req)
    db.commit()
    db.refresh(req)
    return req


@router.post("/me/delete-account")
def delete_my_account(
    body: DeleteAccountRequest,
    db: Session = Depends(get_db),
    current: User = Depends(get_current_user),
):
    """Authenticated self-service account deletion with re-authentication and safe cascade."""
    if current.role == "admin":
        raise HTTPException(400, "Tài khoản Admin không thể tự xóa trực tiếp qua API này để tránh mất quyền quản trị hệ thống.")
    if body.confirm_username.strip() != current.username:
        raise HTTPException(400, "Tên đăng nhập xác nhận không khớp.")
    if body.password:
        if not verify_password(body.password, current.password_hash):
            raise HTTPException(401, "Mật khẩu xác nhận không chính xác.")
    elif not current.google_sub:
        raise HTTPException(400, "Vui lòng nhập mật khẩu hiện tại để xác nhận xóa tài khoản.")

    # Revoke active sessions and unlink external identifiers before deletion
    current.active_session_token = None
    current.google_sub = None
    current.google_email = None
    current.totp_secret = None
    current.pending_totp_secret = None
    current.zalo_chat_id = None
    current.zalo_link_code = None
    current.two_factor_backup_codes = None
    db.execute(update(UserSession).where(UserSession.user_id == current.id).values(is_active=False))
    db.query(PushSubscription).filter(PushSubscription.user_id == current.id).delete()

    # Record anonymized compliance audit entry
    audit_req = PrivacyRequest(
        user_id=None,
        username_snapshot="[deleted]",
        request_type="delete_account",
        requester_role="user",
        details=f"Self-service deletion completed. Reason: {(body.reason or '').strip()[:200]}",
        status="completed",
        resolved_at=datetime.utcnow(),
    )
    db.add(audit_req)
    db.delete(current)
    db.commit()
    return {
        "status": "deleted",
        "message": "Tài khoản và dữ liệu cá nhân đã được xóa khỏi hệ thống chính. Bản sao lưu dự phòng định kỳ sẽ tự động hết hạn trong tối đa 30 ngày.",
    }


@router.get("/privacy-requests", response_model=List[PrivacyRequestOut])
def admin_list_privacy_requests(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return db.scalars(select(PrivacyRequest).order_by(PrivacyRequest.created_at.desc()).limit(200)).all()


@router.patch("/privacy-requests/{req_id}", response_model=PrivacyRequestOut)
def admin_update_privacy_request(
    req_id: int,
    body: PrivacyRequestAdminUpdate,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    req = db.get(PrivacyRequest, req_id)
    if not req:
        raise HTTPException(404, "Không tìm thấy yêu cầu quyền riêng tư")
    req.status = body.status
    if body.admin_note is not None:
        req.admin_note = body.admin_note
    if body.status in ("completed", "rejected"):
        req.resolved_at = datetime.utcnow()
    db.commit()
    db.refresh(req)
    return req


@router.delete("/{uid}", status_code=204)
def delete_user(uid: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    if uid == admin.id:
        raise HTTPException(400, "You cannot delete yourself")
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "User not found")
    db.delete(u)
    db.commit()
    return Response(status_code=204)
