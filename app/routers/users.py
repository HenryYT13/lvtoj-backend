from datetime import datetime, timedelta
import csv
import io
import json
import secrets
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth import (
    get_current_user,
    get_dt_lvt_locked_problem_ids,
    get_optional_user,
    has_role_access,
    hash_password,
    require_admin,
)
from ..notify_service import push_notification
from ..badge_service import award_badge, evaluate_and_award_badges
from ..database import get_db
from ..models import Problem, ProblemBookmark, Submission, User, UserBadge
from ..moderation_service import moderate_content
from ..schemas import (
    UserAboutUpdate,
    UserAvatarUpdate,
    UserOut,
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
    """Public directory of active, approved members (no sensitive PII)."""
    users = db.scalars(
        select(User)
        .where(User.is_approved == True, User.is_banned == False, User.role != "banned")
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
