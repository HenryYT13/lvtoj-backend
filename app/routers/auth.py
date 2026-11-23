import json
import secrets
from typing import Optional
import urllib.parse
import urllib.request

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import config
from ..auth import create_access_token, get_current_user, hash_password, verify_password
from ..database import get_db
from ..discord_notify import format_user_label, notify_discord
from ..models import User, UserSession
from ..moderation_service import moderate_content
from ..schemas import (
    ChangePasswordRequest,
    GoogleCredentialRequest,
    GoogleRegisterRequest,
    RegisterResponse,
    Token,
    UserCreate,
    UserOut,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/register", response_model=RegisterResponse, status_code=201)
def register(body: UserCreate, db: Session = Depends(get_db)):
    if not body.accepted_privacy:
        raise HTTPException(
            400,
            "Bạn phải chấp nhận điều khoản riêng tư và xác nhận đã được phụ huynh / người giám hộ cho phép.",
        )
    if db.scalar(select(User).where(User.username == body.username)):
        raise HTTPException(400, "Tên đăng nhập đã được sử dụng")

    # Tài khoản mới tạo phải chờ Admin duyệt (is_approved=False)
    user = User(
        username=body.username,
        password_hash=hash_password(body.password),
        role="student",
        team_role="Khác",
        is_approved=False,
        is_banned=False,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    notify_discord(
        "🆕 Đăng ký tài khoản mới",
        color=0xF59E0B,
        fields=[
            {"name": "Người dùng", "value": format_user_label(user)},
            {"name": "Trạng thái", "value": "Chờ Admin duyệt"},
        ],
        moderation=("approve_user", "reject_user", user.id),
    )
    return RegisterResponse(
        pending=True,
        message="Đăng ký thành công! Tài khoản của bạn đang chờ Admin duyệt trước khi có thể đăng nhập.",
        user=UserOut.model_validate(user),
    )


def _record_login_session(db: Session, user: User, jti: str, request: Optional[Request]) -> None:
    db.execute(update(UserSession).where(UserSession.user_id == user.id, UserSession.is_active == True).values(is_active=False))
    ip = ""
    ua = ""
    if request is not None:
        fwd = request.headers.get("x-forwarded-for", "")
        ip = (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else ""))[:64]
        ua = (request.headers.get("user-agent") or "")[:255]
    db.add(UserSession(user_id=user.id, jti=jti, ip_address=ip, user_agent=ua, is_active=True))


@router.post("/login", response_model=Token)
def login(request: Request, form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.username == form.username))
    if not user or not verify_password(form.password, user.password_hash):
        raise HTTPException(401, "Tên đăng nhập hoặc mật khẩu không chính xác")
    if user.role == "banned" or getattr(user, "is_banned", False):
        raise HTTPException(403, "Tài khoản của bạn đã bị khóa (banned) do vi phạm tiêu chuẩn cộng đồng.")
    if not getattr(user, "is_approved", True):
        raise HTTPException(403, "Tài khoản của bạn đang chờ Admin duyệt. Vui lòng thử lại sau khi được duyệt.")
    jti = secrets.token_hex(16)
    user.active_session_token = jti
    _record_login_session(db, user, jti, request)
    db.commit()
    return Token(access_token=create_access_token(user, jti=jti), user=UserOut.model_validate(user))


@router.get("/sessions")
def list_my_sessions(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = db.scalars(
        select(UserSession).where(UserSession.user_id == user.id).order_by(UserSession.created_at.desc()).limit(15)
    ).all()
    return [
        {
            "id": r.id,
            "ip_address": r.ip_address,
            "user_agent": r.user_agent,
            "is_active": bool(r.is_active and user.active_session_token == r.jti),
            "created_at": r.created_at,
        }
        for r in rows
    ]


@router.post("/sessions/revoke")
def revoke_my_sessions(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    user.active_session_token = None
    db.execute(update(UserSession).where(UserSession.user_id == user.id, UserSession.is_active == True).values(is_active=False))
    db.commit()
    return {"status": "ok"}


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user


@router.post("/change-password")
def change_password(
    body: ChangePasswordRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not getattr(user, "must_change_password", False):
        if not body.current_password or not verify_password(body.current_password, user.password_hash):
            raise HTTPException(400, "Mật khẩu hiện tại không chính xác")
    user.password_hash = hash_password(body.new_password)
    user.must_change_password = False
    db.commit()
    notify_discord(
        "🔑 Đổi mật khẩu",
        color=0x10B981,
        fields=[{"name": "Người dùng", "value": format_user_label(user)}],
    )
    return {"status": "ok", "message": "Đổi mật khẩu thành công"}


def _verify_google_id_token(credential: str) -> dict:
    if not config.GOOGLE_CLIENT_ID:
        raise HTTPException(501, "Tính năng liên kết Google chưa được cấu hình GOOGLE_CLIENT_ID trên máy chủ.")
    url = "https://oauth2.googleapis.com/tokeninfo?" + urllib.parse.urlencode({"id_token": credential})
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            info = json.loads(resp.read().decode("utf-8"))
    except Exception:
        raise HTTPException(401, "Token Google không hợp lệ hoặc đã hết hạn")
    if info.get("aud") != config.GOOGLE_CLIENT_ID:
        raise HTTPException(401, "Google Client ID không khớp")
    if str(info.get("email_verified")).lower() != "true" or not info.get("sub") or not info.get("email"):
        raise HTTPException(401, "Tài khoản Google chưa xác minh email")
    return info


@router.get("/google/config")
def google_config():
    return {
        "enabled": bool(config.GOOGLE_CLIENT_ID),
        "client_id": config.GOOGLE_CLIENT_ID,
    }


@router.post("/google/link", response_model=UserOut)
def link_google(
    body: GoogleCredentialRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    info = _verify_google_id_token(body.credential)
    sub = info["sub"]
    email = info["email"]
    existing = db.scalar(select(User).where(User.google_sub == sub, User.id != user.id))
    if existing:
        raise HTTPException(400, "Tài khoản Google này đã được liên kết với một tài khoản khác")
    user.google_sub = sub
    user.google_email = email
    db.commit()
    db.refresh(user)
    return user


@router.post("/google/unlink", response_model=UserOut)
def unlink_google(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    user.google_sub = None
    user.google_email = None
    db.commit()
    db.refresh(user)
    return user


@router.post("/google/login", response_model=Token)
def google_login(request: Request, body: GoogleCredentialRequest, db: Session = Depends(get_db)):
    info = _verify_google_id_token(body.credential)
    user = db.scalar(select(User).where(User.google_sub == info["sub"]))
    if not user:
        raise HTTPException(404, "Tài khoản Google này chưa được liên kết với tài khoản LVTOJ nào. Hãy đăng ký bằng Google hoặc đăng nhập bằng mật khẩu để liên kết.")
    if user.role == "banned" or getattr(user, "is_banned", False):
        raise HTTPException(403, "Tài khoản của bạn đã bị khóa (banned) do vi phạm tiêu chuẩn cộng đồng.")
    if not getattr(user, "is_approved", True):
        raise HTTPException(403, "Tài khoản của bạn đang chờ Admin duyệt.")
    jti = secrets.token_hex(16)
    user.active_session_token = jti
    _record_login_session(db, user, jti, request)
    db.commit()
    return Token(access_token=create_access_token(user, jti=jti), user=UserOut.model_validate(user))


@router.post("/google/verify")
def google_verify(body: GoogleCredentialRequest, db: Session = Depends(get_db)):
    info = _verify_google_id_token(body.credential)
    existing = db.scalar(select(User).where(User.google_sub == info["sub"]))
    return {
        "email": info["email"],
        "name": info.get("name", ""),
        "already_linked": bool(existing),
    }


@router.post("/google/register", response_model=RegisterResponse, status_code=201)
def google_register(body: GoogleRegisterRequest, db: Session = Depends(get_db)):
    if not body.accepted_privacy:
        raise HTTPException(
            400,
            "Bạn phải chấp nhận điều khoản riêng tư và xác nhận đã được phụ huynh / người giám hộ cho phép.",
        )
    info = _verify_google_id_token(body.credential)
    sub = info["sub"]
    email = info["email"]
    if db.scalar(select(User).where(User.google_sub == sub)):
        raise HTTPException(400, "Tài khoản Google này đã được liên kết với một tài khoản khác.")
    if db.scalar(select(User).where(User.username == body.username)):
        raise HTTPException(400, "Tên đăng nhập đã được sử dụng")

    user = User(
        username=body.username,
        display_name=(info.get("name") or "").strip()[:64] or None,
        password_hash=hash_password(body.password),
        role="student",
        team_role="Khác",
        is_approved=False,
        is_banned=False,
        google_sub=sub,
        google_email=email,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    notify_discord(
        "🆕 Đăng ký tài khoản mới",
        color=0xF59E0B,
        fields=[
            {"name": "Người dùng", "value": format_user_label(user)},
            {"name": "Trạng thái", "value": "Chờ Admin duyệt"},
        ],
        moderation=("approve_user", "reject_user", user.id),
    )
    return RegisterResponse(
        pending=True,
        message="Đăng ký bằng Google thành công! Tài khoản của bạn đang chờ Admin duyệt trước khi có thể đăng nhập.",
        user=UserOut.model_validate(user),
    )
