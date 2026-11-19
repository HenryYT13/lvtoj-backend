from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import create_access_token, get_current_user, hash_password, verify_password
from ..database import get_db
from ..models import User
from ..moderation_service import moderate_content
from ..schemas import ChangePasswordRequest, RegisterResponse, Token, UserCreate, UserOut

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
    return RegisterResponse(
        pending=True,
        message="Đăng ký thành công! Tài khoản của bạn đang chờ Admin duyệt trước khi có thể đăng nhập.",
        user=UserOut.model_validate(user),
    )


@router.post("/login", response_model=Token)
def login(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.username == form.username))
    if not user or not verify_password(form.password, user.password_hash):
        raise HTTPException(401, "Tên đăng nhập hoặc mật khẩu không chính xác")
    if user.role == "banned" or getattr(user, "is_banned", False):
        raise HTTPException(403, "Tài khoản của bạn đã bị khóa (banned) do vi phạm tiêu chuẩn cộng đồng.")
    if not getattr(user, "is_approved", True):
        raise HTTPException(403, "Tài khoản của bạn đang chờ Admin duyệt. Vui lòng thử lại sau khi được duyệt.")
    return Token(access_token=create_access_token(user), user=UserOut.model_validate(user))


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user


@router.post("/change-password")
def change_password(
    body: ChangePasswordRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(400, "Mật khẩu hiện tại không chính xác")
    user.password_hash = hash_password(body.new_password)
    db.commit()
    return {"status": "ok", "message": "Đổi mật khẩu thành công"}
