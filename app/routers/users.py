from typing import List

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import hash_password, require_admin
from ..database import get_db
from ..models import User
from ..schemas import UserOut, UserUpdate

router = APIRouter(prefix="/api/users", tags=["users"])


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
    if body.password:
        u.password_hash = hash_password(body.password)
    db.commit()
    return u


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
