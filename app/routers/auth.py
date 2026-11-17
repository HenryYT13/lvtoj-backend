from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import create_access_token, get_current_user, hash_password, verify_password
from ..database import get_db
from ..models import User
from ..moderation_service import moderate_content
from ..schemas import Token, UserCreate, UserOut

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/register", response_model=Token, status_code=201)
def register(body: UserCreate, db: Session = Depends(get_db)):
    if db.scalar(select(User).where(User.username == body.username)):
        raise HTTPException(400, "Tên đăng nhập đã được sử dụng")

    # Không tự block username khi đăng ký; admin duyệt thủ công trong trang quản trị
    user = User(username=body.username, password_hash=hash_password(body.password), role="student", is_banned=False)
    db.add(user)
    db.commit()
    return Token(access_token=create_access_token(user), user=UserOut.model_validate(user))


@router.post("/login", response_model=Token)
def login(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.username == form.username))
    if not user or not verify_password(form.password, user.password_hash):
        raise HTTPException(401, "Tên đăng nhập hoặc mật khẩu không chính xác")
    if user.role == "banned" or getattr(user, "is_banned", False):
        raise HTTPException(403, "Tài khoản của bạn đã bị khóa (banned) do vi phạm tiêu chuẩn cộng đồng.")
    return Token(access_token=create_access_token(user), user=UserOut.model_validate(user))


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user
