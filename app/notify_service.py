"""In-app notification + VAPID Web Push helpers for LVTOJ."""

import json
import logging
import threading
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .database import SessionLocal
from .models import Notification, PushSubscription, User

logger = logging.getLogger(__name__)


def _send_vapid_push_async(user_ids: List[int], title: str, message: str, link: Optional[str]) -> None:
    """Dispatch VAPID Web Push notifications in a background daemon thread."""
    if not config.VAPID_PRIVATE_KEY or not config.VAPID_PUBLIC_KEY or not user_ids:
        return

    payload = json.dumps(
        {
            "title": title[:120],
            "body": message[:240],
            "url": link or "/",
        },
        ensure_ascii=False,
    )

    def _worker() -> None:
        try:
            from pywebpush import WebPushException, webpush
        except Exception:
            return
        db = SessionLocal()
        try:
            subs = db.scalars(select(PushSubscription).where(PushSubscription.user_id.in_(user_ids))).all()
            if not subs:
                return
            expired_ids: List[int] = []
            for sub in subs:
                try:
                    webpush(
                        subscription_info={
                            "endpoint": sub.endpoint,
                            "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
                        },
                        data=payload,
                        vapid_private_key=config.VAPID_PRIVATE_KEY,
                        vapid_claims={"sub": config.VAPID_CLAIM_EMAIL},
                        ttl=86400,
                    )
                except WebPushException as exc:
                    if exc.response is not None and exc.response.status_code in (404, 410):
                        expired_ids.append(sub.id)
                except Exception as exc:
                    logger.debug("WebPush send failed: %s", exc)
            if expired_ids:
                for eid in expired_ids:
                    obj = db.get(PushSubscription, eid)
                    if obj:
                        db.delete(obj)
                db.commit()
        finally:
            db.close()

    threading.Thread(target=_worker, daemon=True).start()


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
    """Create an in-app notification for a single user and send VAPID Web Push."""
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
    _send_vapid_push_async([user_id], title, message, link)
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

    user_ids = list(db.scalars(stmt).all())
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
    _send_vapid_push_async(user_ids, title, message, link)
    return len(user_ids)
