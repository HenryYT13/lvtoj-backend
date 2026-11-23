"""In-app notification helpers for LVTOJ."""

from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Notification, User


def push_notification(
    db: Session,
    user_id: int,
    title: str,
    message: str = "",
    *,
    kind: str = "info",
    link: Optional[str] = None,
    commit: bool = True,
) -> Notification:
    """Create an in-app notification for a single user."""
    notif = Notification(
        user_id=user_id,
        kind=kind[:32],
        title=title[:200],
        message=message[:2000],
        link=link[:255] if link else None,
        is_read=False,
    )
    db.add(notif)
    if commit:
        db.commit()
        db.refresh(notif)
    return notif


def broadcast_notification(
    db: Session,
    title: str,
    message: str = "",
    *,
    kind: str = "admin",
    link: Optional[str] = None,
    target_role: Optional[str] = None,
    target_user_id: Optional[int] = None,
) -> int:
    """Send a notification from Admin to one user, a specific role, or all approved users."""
    if target_user_id is not None:
        u = db.get(User, target_user_id)
        if not u:
            return 0
        push_notification(db, u.id, title, message, kind=kind, link=link, commit=True)
        return 1

    stmt = select(User.id).where(User.is_approved == True, User.is_banned == False, User.role != "banned")
    if target_role and target_role != "all":
        stmt = stmt.where((User.team_role == target_role) | (User.role == target_role))

    user_ids = db.scalars(stmt).all()
    if not user_ids:
        return 0

    for uid in user_ids:
        db.add(
            Notification(
                user_id=uid,
                kind=kind[:32],
                title=title[:200],
                message=message[:2000],
                link=link[:255] if link else None,
                is_read=False,
            )
        )
    db.commit()
    return len(user_ids)
