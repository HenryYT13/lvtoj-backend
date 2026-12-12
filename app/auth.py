from datetime import datetime, timedelta
from typing import Optional, Set

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import SECRET_KEY, ALGORITHM, ACCESS_TOKEN_EXPIRE_MINUTES
from .database import get_db
from .models import Contest, ContestProblem, Exam, ExamProblem, Problem, User

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)


def hash_password(p: str) -> str:
    return pwd_context.hash(p)


def verify_password(p: str, h: str) -> bool:
    return pwd_context.verify(p, h)


def create_access_token(user: User, *, jti: str) -> str:
    exp = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    payload = {"scope": "access", "sub": str(user.id), "role": user.role, "exp": exp}
    if not jti:
        raise ValueError("Missing session ID")
    payload["jti"] = jti
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def create_temp_2fa_token(user_id: int) -> str:
    """Create a short-lived token valid for 5 minutes solely for 2FA verification."""
    exp = datetime.utcnow() + timedelta(minutes=5)
    payload = {"sub": str(user_id), "scope": "2fa_pending", "exp": exp}
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def verify_temp_2fa_token(token: str) -> int:
    """Verify short-lived 2FA token and return user_id."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("scope") != "2fa_pending":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Phiên xác thực 2FA không hợp lệ")
        return int(payload.get("sub"))
    except (JWTError, TypeError, ValueError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Phiên xác thực 2FA đã hết hạn hoặc không hợp lệ. Vui lòng đăng nhập lại.")



def get_optional_user(token: Optional[str] = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> Optional[User]:
    if not token:
        return None
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        uid = int(payload.get("sub"))
    except (JWTError, TypeError, ValueError):
        return None
    user = db.get(User, uid)
    if not user:
        return None
    active_tok = getattr(user, "active_session_token", None)
    token_jti = payload.get("jti")
    if payload.get("scope") != "access" or not payload.get("exp"):
        return None
    if not active_tok or token_jti != active_tok:
        return None
    return user


def get_current_user(user: Optional[User] = Depends(get_optional_user)) -> User:
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated", headers={"WWW-Authenticate": "Bearer"})
    if user.role == "banned" or getattr(user, "is_banned", False):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tài khoản của bạn đã bị khóa (banned) do vi phạm quy tắc cộng đồng.")
    if not getattr(user, "is_approved", True):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tài khoản của bạn đang chờ Admin duyệt.")
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin only")
    return user


def is_user_temp_locked(user: Optional[User]) -> bool:
    if not user or user.role == "admin":
        return False
    locked_until = getattr(user, "locked_until", None)
    return bool(locked_until and locked_until > datetime.utcnow())


def require_not_temp_locked(user: User) -> None:
    if is_user_temp_locked(user):
        until_str = user.locked_until.strftime("%H:%M %d/%m/%Y UTC")
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Tài khoản của bạn đang bị khoá tạm thời đến {until_str}. Bạn vẫn có thể xem đề nhưng không thể thử test hay nộp bài.",
        )


def has_role_access(user: Optional[User], allowed_role: Optional[str]) -> bool:
    if not allowed_role:
        return True
    if not user:
        return False
    if user.role == "admin":
        return True
    if not getattr(user, "is_approved", True) or user.role == "banned" or getattr(user, "is_banned", False):
        return False
    return getattr(user, "team_role", "Khác") == allowed_role


def get_dt_lvt_locked_problem_ids(db: Session) -> Set[int]:
    """Return problem IDs locked behind 'H/S đội tuyển LVT' (directly or via Exam/Contest)."""
    pids: Set[int] = set(
        db.scalars(select(Problem.id).where(Problem.allowed_role == "H/S đội tuyển LVT")).all()
    )
    pids.update(
        db.scalars(
            select(ExamProblem.problem_id)
            .join(Exam, Exam.id == ExamProblem.exam_id)
            .where(Exam.allowed_role == "H/S đội tuyển LVT")
        ).all()
    )
    pids.update(
        db.scalars(
            select(ContestProblem.problem_id)
            .join(Contest, Contest.id == ContestProblem.contest_id)
            .where(Contest.allowed_role == "H/S đội tuyển LVT")
        ).all()
    )
    return pids
