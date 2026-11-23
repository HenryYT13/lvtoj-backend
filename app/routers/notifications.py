from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..auth import get_current_user, require_admin
from ..database import get_db
from ..models import Notification, User
from ..notify_service import broadcast_notification
from ..schemas import NotificationBroadcastRequest, NotificationListOut, NotificationOut

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


@router.get("", response_model=NotificationListOut)
def list_notifications(
    since_id: Optional[int] = Query(None, ge=0),
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    stmt = select(Notification).where(Notification.user_id == user.id)
    if since_id is not None:
        stmt = stmt.where(Notification.id > since_id)
    items = db.scalars(stmt.order_by(Notification.id.desc()).limit(limit)).all()
    unread_count = db.scalar(
        select(func.count(Notification.id)).where(
            Notification.user_id == user.id,
            Notification.is_read == False,
        )
    ) or 0
    return NotificationListOut(
        items=[NotificationOut.model_validate(n) for n in items],
        unread_count=int(unread_count),
    )


@router.post("/{nid}/read")
def mark_read(
    nid: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    n = db.get(Notification, nid)
    if not n or n.user_id != user.id:
        raise HTTPException(404, "Không tìm thấy thông báo")
    n.is_read = True
    db.commit()
    return {"status": "ok"}


@router.post("/read-all")
def mark_all_read(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    db.execute(
        update(Notification)
        .where(Notification.user_id == user.id, Notification.is_read == False)
        .values(is_read=True)
    )
    db.commit()
    return {"status": "ok"}


@router.post("/broadcast")
def admin_broadcast(
    body: NotificationBroadcastRequest,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    sent = broadcast_notification(
        db,
        title=body.title.strip(),
        message=body.message.strip(),
        kind="admin",
        link=body.link.strip() if body.link else None,
        target_role=body.target_role,
        target_user_id=body.target_user_id,
    )
    return {"status": "ok", "sent_count": sent}
