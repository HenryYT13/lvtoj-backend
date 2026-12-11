import asyncio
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
from ..auth import (
    create_access_token,
    create_temp_2fa_token,
    get_current_user,
    hash_password,
    verify_password,
    verify_temp_2fa_token,
)
from ..database import get_db
from ..discord_notify import format_user_label, notify_discord
from ..models import ConsentRecord, User, UserSession
from ..moderation_service import moderate_content
from ..schemas import (
    ChangePasswordRequest,
    Disable2FARequest,
    GoogleCredentialRequest,
    GoogleRegisterRequest,
    RegisterResponse,
    ResendZaloOTPRequest,
    Token,
    TotpSetupResponse,
    UserCreate,
    UserOut,
    VerifyCodeRequest,
    VerifyLogin2FARequest,
    ZaloDirectLinkRequest,
    ZaloSetupResponse,
)
from ..two_factor_service import (
    generate_backup_codes,
    generate_and_save_otp,
    generate_totp_setup,
    get_remaining_backup_codes_count,
    verify_and_consume_backup_code,
    verify_and_consume_otp,
    verify_totp_code,
)
from ..zalo_service import handle_zalo_webhook_payload, send_zalo_message

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _extract_client_ip(request: Optional[Request]) -> str:
    if request is None:
        return ""
    fwd = request.headers.get("x-forwarded-for", "")
    return (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else ""))[:64]


def _validate_and_prepare_registration_consents(body) -> tuple[str, bool, str, str]:
    if not body.accepted_privacy:
        raise HTTPException(
            400,
            "Bạn phải chấp nhận Chính sách Quyền riêng tư trước khi đăng ký.",
        )
    if getattr(body, "accepted_terms", None) is False:
        raise HTTPException(
            400,
            "Bạn phải đồng ý với Điều khoản dịch vụ (Terms of Service) trước khi đăng ký.",
        )
    age_band = getattr(body, "age_band", "unknown") or "unknown"
    guardian_ack = bool(getattr(body, "guardian_acknowledged", False))
    if age_band == "under_16" and not guardian_ack:
        raise HTTPException(
            400,
            "Người dùng dưới 16 tuổi cần xác nhận có sự đồng ý của cha mẹ hoặc người giám hộ hợp pháp.",
        )
    p_ver = (getattr(body, "privacy_version", None) or "2026-12-06")[:32]
    t_ver = (getattr(body, "terms_version", None) or "2026-12-06")[:32]
    return age_band, guardian_ack, p_ver, t_ver


def _save_registration_consents(
    db: Session,
    user: User,
    age_band: str,
    guardian_ack: bool,
    p_ver: str,
    t_ver: str,
    method: str,
    request: Optional[Request],
) -> None:
    ip = _extract_client_ip(request)
    db.add(
        ConsentRecord(
            user_id=user.id,
            purpose="privacy_policy",
            policy_version=p_ver,
            granted=True,
            method=method,
            age_band_at_time=age_band,
            ip_address=ip,
        )
    )
    db.add(
        ConsentRecord(
            user_id=user.id,
            purpose="terms_of_service",
            policy_version=t_ver,
            granted=True,
            method=method,
            age_band_at_time=age_band,
            ip_address=ip,
        )
    )
    if guardian_ack:
        db.add(
            ConsentRecord(
                user_id=user.id,
                purpose="guardian_acknowledgment",
                policy_version=p_ver,
                granted=True,
                method=method,
                age_band_at_time=age_band,
                ip_address=ip,
            )
        )


@router.post("/register", response_model=RegisterResponse, status_code=201)
def register(body: UserCreate, request: Request, db: Session = Depends(get_db)):
    age_band, guardian_ack, p_ver, t_ver = _validate_and_prepare_registration_consents(body)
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
        age_band=age_band,
        public_profile=(age_band != "under_16"),
        privacy_policy_version=p_ver,
        terms_version=t_ver,
        guardian_acknowledged=guardian_ack,
    )
    db.add(user)
    db.flush()
    _save_registration_consents(db, user, age_band, guardian_ack, p_ver, t_ver, "register_form", request)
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
async def login(request: Request, form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.username == form.username))
    if not user or not verify_password(form.password, user.password_hash):
        raise HTTPException(401, "Tên đăng nhập hoặc mật khẩu không chính xác")
    if user.role == "banned" or getattr(user, "is_banned", False):
        raise HTTPException(403, "Tài khoản của bạn đã bị khóa (banned) do vi phạm tiêu chuẩn cộng đồng.")
    if not getattr(user, "is_approved", True):
        raise HTTPException(403, "Tài khoản của bạn đang chờ Admin duyệt. Vui lòng thử lại sau khi được duyệt.")

    # Kiểm tra xác thực 2 bước (2FA)
    if getattr(user, "two_factor_enabled", False):
        temp_token = create_temp_2fa_token(user.id)
        methods = []
        if getattr(user, "totp_enabled", False):
            methods.append("totp")
        if getattr(user, "zalo_2fa_enabled", False):
            methods.append("zalo")
            if user.zalo_chat_id:
                otp = generate_and_save_otp(user.id, db, channel="zalo")
                asyncio.create_task(
                    send_zalo_message(
                        user.zalo_chat_id,
                        f"🔐 [LVTOJ] Mã OTP đăng nhập của bạn là: {otp}\n"
                        f"Mã có hiệu lực trong 5 phút. Vui lòng không cung cấp mã này cho người khác.",
                    )
                )
        return Token(
            two_factor_required=True,
            temp_token=temp_token,
            methods=methods,
            zalo_chat_id_masked=user.zalo_chat_id_masked,
        )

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
async def google_login(request: Request, body: GoogleCredentialRequest, db: Session = Depends(get_db)):
    info = _verify_google_id_token(body.credential)
    user = db.scalar(select(User).where(User.google_sub == info["sub"]))
    if not user:
        raise HTTPException(404, "Tài khoản Google này chưa được liên kết với tài khoản LVTOJ nào. Hãy đăng ký bằng Google hoặc đăng nhập bằng mật khẩu để liên kết.")
    if user.role == "banned" or getattr(user, "is_banned", False):
        raise HTTPException(403, "Tài khoản của bạn đã bị khóa (banned) do vi phạm tiêu chuẩn cộng đồng.")
    if not getattr(user, "is_approved", True):
        raise HTTPException(403, "Tài khoản của bạn đang chờ Admin duyệt.")

    # Khi đăng nhập bằng Google, danh tính và 2FA đã được Google bảo vệ nên không bắt buộc xác thực lại 2FA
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
def google_register(body: GoogleRegisterRequest, request: Request, db: Session = Depends(get_db)):
    age_band, guardian_ack, p_ver, t_ver = _validate_and_prepare_registration_consents(body)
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
        age_band=age_band,
        public_profile=(age_band != "under_16"),
        privacy_policy_version=p_ver,
        terms_version=t_ver,
        guardian_acknowledged=guardian_ack,
    )
    db.add(user)
    db.flush()
    _save_registration_consents(db, user, age_band, guardian_ack, p_ver, t_ver, "google_register", request)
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


# =========================================================================
# Two-Factor Authentication (2FA) Endpoints: TOTP & Zalo Bot
# =========================================================================


@router.get("/2fa/status")
def get_2fa_status(user: User = Depends(get_current_user)):
    """Lấy trạng thái cấu hình 2FA hiện tại của người dùng."""
    return {
        "two_factor_enabled": bool(getattr(user, "two_factor_enabled", False)),
        "totp_enabled": bool(getattr(user, "totp_enabled", False)),
        "zalo_2fa_enabled": bool(getattr(user, "zalo_2fa_enabled", False)),
        "zalo_chat_id": user.zalo_chat_id,
        "zalo_chat_id_masked": user.zalo_chat_id_masked,
        "remaining_backup_codes": get_remaining_backup_codes_count(user),
        "bot_configured": bool(getattr(config, "ZALO_BOT_TOKEN", "")),
        "bot_name": getattr(config, "ZALO_BOT_NAME", "LVTOJ Bot"),
    }


@router.post("/2fa/totp/setup", response_model=TotpSetupResponse)
def totp_setup(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Tạo secret TOTP mới, mã provisioning URI và mã QR dạng SVG."""
    secret, otpauth_url, qr_code_svg = generate_totp_setup(user.username)
    user.pending_totp_secret = secret
    db.commit()
    return TotpSetupResponse(
        secret=secret,
        otpauth_url=otpauth_url,
        qr_code_svg=qr_code_svg,
    )


@router.post("/2fa/totp/enable")
def totp_enable(
    body: VerifyCodeRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Xác nhận mã 6 số từ Authenticator và kích hoạt TOTP 2FA."""
    if not user.pending_totp_secret:
        raise HTTPException(
            400, "Chưa bắt đầu thiết lập Authenticator hoặc phiên thiết lập đã hết hạn. Hãy bấm thử lại."
        )

    if not verify_totp_code(user.pending_totp_secret, body.code):
        raise HTTPException(
            400, "Mã xác thực 6 số không chính xác. Vui lòng kiểm tra lại đồng hồ trên điện thoại của bạn."
        )

    user.totp_secret = user.pending_totp_secret
    user.pending_totp_secret = None
    user.totp_enabled = True
    user.two_factor_enabled = True

    backup_codes = None
    if not user.two_factor_backup_codes or get_remaining_backup_codes_count(user) == 0:
        plain_codes, hashed_json = generate_backup_codes(8)
        user.two_factor_backup_codes = hashed_json
        backup_codes = plain_codes

    db.commit()
    return {
        "status": "ok",
        "message": "Kích hoạt xác thực qua ứng dụng Authenticator thành công!",
        "backup_codes": backup_codes,
    }


@router.post("/2fa/zalo/setup", response_model=ZaloSetupResponse)
def zalo_setup(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Tạo mã liên kết Zalo dạng LVT-XXXXXX cho tài khoản."""
    code = f"LVT-{secrets.token_hex(3).upper()}"
    user.zalo_link_code = code
    db.commit()

    webhook_url = f"{config.PUBLIC_BASE_URL}/api/auth/2fa/zalo/webhook"
    return ZaloSetupResponse(
        link_code=code,
        bot_name=getattr(config, "ZALO_BOT_NAME", "LVTOJ Bot"),
        bot_available=bool(getattr(config, "ZALO_BOT_TOKEN", "")),
        webhook_url=webhook_url,
    )


@router.post("/2fa/zalo/direct-link")
async def zalo_direct_link(
    body: ZaloDirectLinkRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Gửi mã OTP 6 số qua Zalo Bot tới Zalo Chat ID để xác nhận liên kết."""
    chat_id = body.chat_id.strip()
    otp = generate_and_save_otp(user.id, db, channel="zalo_link")

    bot_token = getattr(config, "ZALO_BOT_TOKEN", "")
    if not bot_token:
        # Trong môi trường chưa cấu hình token Zalo Bot hoặc testing
        return {
            "status": "otp_generated",
            "message": f"Mã OTP đã tạo. (Máy chủ chưa cấu hình ZALO_BOT_TOKEN; trong môi trường thử nghiệm, mã của bạn là: {otp})",
            "demo_code": otp,
        }

    ok = await send_zalo_message(
        chat_id,
        f"🔐 [LVTOJ] Mã xác thực liên kết Zalo 2FA của bạn là: {otp}\n"
        f"Mã có hiệu lực trong 5 phút. Vui lòng nhập mã này trên LVTOJ để hoàn tất kích hoạt.",
    )
    if not ok:
        raise HTTPException(
            502,
            "Không thể gửi tin nhắn qua Zalo Bot tới Chat ID này. Vui lòng kiểm tra lại Zalo ID hoặc đảm bảo bạn đã bấm Quan tâm / Bắt đầu trò chuyện với Bot trước.",
        )
    return {
        "status": "otp_sent",
        "message": f"Đã gửi mã xác thực 6 số qua Zalo của bạn ({chat_id[:2]}****{chat_id[-2:] if len(chat_id) > 4 else ''}).",
    }


@router.post("/2fa/zalo/verify-direct-link")
def zalo_verify_direct_link(
    body: VerifyLogin2FARequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Xác nhận mã OTP Zalo và hoàn tất kích hoạt 2FA qua Zalo Bot."""
    # temp_token carries chat_id for direct link verification
    chat_id = body.temp_token.strip()
    if not verify_and_consume_otp(user.id, body.code, db, channel="zalo_link"):
        raise HTTPException(400, "Mã xác thực Zalo không chính xác hoặc đã hết hạn.")

    user.zalo_chat_id = chat_id
    user.zalo_2fa_enabled = True
    user.two_factor_enabled = True

    backup_codes = None
    if not user.two_factor_backup_codes or get_remaining_backup_codes_count(user) == 0:
        plain_codes, hashed_json = generate_backup_codes(8)
        user.two_factor_backup_codes = hashed_json
        backup_codes = plain_codes

    db.commit()
    return {
        "status": "ok",
        "message": "Liên kết và kích hoạt xác thực qua Bot Zalo thành công!",
        "backup_codes": backup_codes,
    }


@router.post("/2fa/zalo/webhook")
async def zalo_webhook(request: Request, db: Session = Depends(get_db)):
    """Webhook nhận tin nhắn và lệnh từ Bot Zalo (chẳng hạn /link LVT-XXXXXX)."""
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON payload")

    return await handle_zalo_webhook_payload(payload, db)


@router.post("/2fa/verify-login", response_model=Token)
def verify_login_2fa(
    request: Request,
    body: VerifyLogin2FARequest,
    db: Session = Depends(get_db),
):
    """Xác thực mã 2FA (Authenticator TOTP, OTP Zalo hoặc Mã khôi phục) để hoàn tất đăng nhập."""
    user_id = verify_temp_2fa_token(body.temp_token)
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(404, "Không tìm thấy người dùng")

    clean_code = body.code.strip()
    valid = False

    # 1. Thử xác thực mã TOTP từ Authenticator App
    if getattr(user, "totp_enabled", False) and user.totp_secret:
        if verify_totp_code(user.totp_secret, clean_code):
            valid = True

    # 2. Thử xác thực mã OTP gửi qua Zalo Bot
    if not valid and getattr(user, "zalo_2fa_enabled", False):
        if verify_and_consume_otp(user.id, clean_code, db, channel="zalo"):
            valid = True

    # 3. Thử mã khôi phục dự phòng (Backup Recovery Code)
    if not valid:
        if verify_and_consume_backup_code(user, clean_code, db):
            valid = True

    if not valid:
        raise HTTPException(400, "Mã xác thực 2FA không chính xác hoặc đã hết hạn.")

    jti = secrets.token_hex(16)
    user.active_session_token = jti
    _record_login_session(db, user, jti, request)
    db.commit()

    return Token(
        access_token=create_access_token(user, jti=jti),
        user=UserOut.model_validate(user),
    )


@router.post("/2fa/resend-zalo-otp")
async def resend_zalo_otp(body: ResendZaloOTPRequest, db: Session = Depends(get_db)):
    """Gửi lại mã OTP qua Zalo Bot khi đang đăng nhập 2FA."""
    user_id = verify_temp_2fa_token(body.temp_token)
    user = db.get(User, user_id)
    if not user or not getattr(user, "zalo_2fa_enabled", False) or not user.zalo_chat_id:
        raise HTTPException(400, "Tài khoản của bạn chưa kích hoạt xác thực qua Zalo.")

    otp = generate_and_save_otp(user.id, db, channel="zalo")
    ok = await send_zalo_message(
        user.zalo_chat_id,
        f"🔐 [LVTOJ] Mã OTP đăng nhập mới của bạn là: {otp}\n"
        f"Mã có hiệu lực trong 5 phút. Vui lòng không chia sẻ mã này cho bất kỳ ai.",
    )
    if not ok:
        # Nếu chưa có token thì báo nhẹ nhàng
        if not getattr(config, "ZALO_BOT_TOKEN", ""):
            return {"status": "ok", "message": f"Mã OTP thử nghiệm là: {otp}"}
        raise HTTPException(502, "Không thể gửi tin nhắn qua Zalo Bot. Vui lòng thử lại sau.")

    return {"status": "ok", "message": "Đã gửi lại mã OTP qua Zalo"}


@router.post("/2fa/disable")
def disable_2fa(
    body: Disable2FARequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Tắt tính năng xác thực hai bước (yêu cầu mật khẩu hoặc mã 2FA)."""
    verified = False
    if body.password and verify_password(body.password, user.password_hash):
        verified = True
    elif body.code:
        if getattr(user, "totp_enabled", False) and user.totp_secret and verify_totp_code(user.totp_secret, body.code):
            verified = True
        elif verify_and_consume_backup_code(user, body.code, db):
            verified = True

    if not verified:
        raise HTTPException(400, "Mật khẩu hiện tại hoặc mã xác thực không chính xác.")

    user.two_factor_enabled = False
    user.totp_enabled = False
    user.totp_secret = None
    user.pending_totp_secret = None
    user.zalo_2fa_enabled = False
    user.zalo_chat_id = None
    user.zalo_link_code = None
    user.two_factor_backup_codes = None
    db.commit()

    return {"status": "ok", "message": "Đã tắt xác thực hai bước (2FA) thành công."}


@router.post("/2fa/regenerate-backup-codes")
def regenerate_backup_codes_endpoint(
    body: VerifyCodeRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Tạo lại 8 mã khôi phục dự phòng mới (yêu cầu mã 2FA hoặc mật khẩu)."""
    if not getattr(user, "two_factor_enabled", False):
        raise HTTPException(400, "Tài khoản chưa bật xác thực hai bước.")

    valid = False
    if getattr(user, "totp_enabled", False) and user.totp_secret and verify_totp_code(user.totp_secret, body.code):
        valid = True
    elif verify_password(body.code, user.password_hash):
        valid = True

    if not valid:
        raise HTTPException(400, "Mã 2FA hoặc mật khẩu không chính xác.")

    plain_codes, hashed_json = generate_backup_codes(8)
    user.two_factor_backup_codes = hashed_json
    db.commit()
    return {"backup_codes": plain_codes}

