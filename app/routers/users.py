from typing import List

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import hash_password, require_admin
from ..database import get_db
from ..models import User
from ..moderation_service import check_username_with_groq_ai, moderate_content
from ..schemas import UserOut, UserUpdate

router = APIRouter(prefix="/api/users", tags=["users"])


class CheckUsernameInput(BaseModel):
    username: str


@router.get("", response_model=List[UserOut])
def list_users(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return db.scalars(select(User).order_by(User.id)).all()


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
    if body.is_banned is not None:
        if u.id == admin.id and body.is_banned:
            raise HTTPException(400, "You cannot ban yourself")
        u.is_banned = body.is_banned
        if body.is_banned:
            u.role = "banned"
    if body.password:
        u.password_hash = hash_password(body.password)
    db.commit()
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


@router.post("/scan-usernames-groq")
def scan_all_usernames_groq(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    """Scan all non-admin usernames using Groq AI and return report for manual review (No auto-ban)."""
    users = db.scalars(select(User).where(User.id != admin.id)).all()
    results = []
    for u in users:
        is_pass, reason = check_username_with_groq_ai(u.username)
        results.append({
            "id": u.id,
            "username": u.username,
            "is_flagged": not is_pass,
            "reason": reason,
            "role": u.role,
            "is_banned": bool(u.role == "banned" or getattr(u, "is_banned", False)),
        })
    return {
        "scanned_count": len(users),
        "flagged_count": sum(1 for r in results if r["is_flagged"]),
        "results": results,
    }


@router.post("/check-username-groq")
def check_single_username_groq(body: CheckUsernameInput, _: User = Depends(require_admin)):
    """Check a single username with Groq AI."""
    is_pass, reason = check_username_with_groq_ai(body.username)
    return {
        "username": body.username,
        "pass": is_pass,
        "reason": reason,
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
