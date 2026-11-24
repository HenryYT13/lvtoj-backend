from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .. import config
from ..auth import get_current_user, require_admin
from ..database import get_db
from ..models import Notification, PushSubscription, User
from ..notify_service import broadcast_notification
from ..schemas import NotificationBroadcastRequest, NotificationListOut, NotificationOut, PushSubscriptionIn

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


@router.delete("/{nid}")
def delete_notification(
    nid: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    n = db.get(Notification, nid)
    if not n or (n.user_id != user.id and user.role != "admin"):
        raise HTTPException(404, "Không tìm thấy thông báo")
    db.delete(n)
    db.commit()
    return {"status": "ok"}


@router.get("/admin/broadcasts")
def admin_list_broadcasts(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    from sqlalchemy import desc
    notifs = db.scalars(
        select(Notification)
        .order_by(desc(Notification.id))
        .limit(200)
    ).all()
    groups = {}
    for n in notifs:
        key = (n.title, n.message or "", n.link or "", str(n.created_at)[:16])
        if key not in groups:
            groups[key] = {
                "sample_id": n.id,
                "title": n.title,
                "message": n.message or "",
                "link": n.link or "",
                "kind": n.kind,
                "created_at": n.created_at.isoformat() if n.created_at else "",
                "recipient_count": 0,
            }
        groups[key]["recipient_count"] += 1
    return {"items": list(groups.values())}


@router.delete("/admin/broadcast/{sample_id}")
def admin_delete_broadcast(
    sample_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    target = db.get(Notification, sample_id)
    if not target:
        raise HTTPException(404, "Không tìm thấy thông báo")
    stmt = select(Notification).where(
        Notification.title == target.title,
        Notification.message == target.message,
    )
    matches = db.scalars(stmt).all()
    count = len(matches)
    for n in matches:
        db.delete(n)
    db.commit()
    return {"status": "ok", "deleted_count": count}


@router.delete("/admin/clear-all")
def admin_clear_all_notifications(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Admin deletes all notifications across the whole system for ALL users."""
    notifications = db.scalars(select(Notification)).all()
    count = len(notifications)
    for n in notifications:
        db.delete(n)
    db.commit()
    return {"status": "ok", "deleted_count": count}


@router.delete("")
def delete_all_notifications(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    notifications = db.scalars(select(Notification).where(Notification.user_id == user.id)).all()
    count = len(notifications)
    for n in notifications:
        db.delete(n)
    db.commit()
    return {"status": "ok", "deleted_count": count}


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


@router.get("/vapid-public-key")
def get_vapid_public_key():
    return {
        "enabled": bool(config.VAPID_PUBLIC_KEY and config.VAPID_PRIVATE_KEY),
        "public_key": config.VAPID_PUBLIC_KEY,
    }


@router.post("/subscribe")
def subscribe_push(
    body: PushSubscriptionIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    p256dh = str((body.keys or {}).get("p256dh") or "").strip()
    auth_key = str((body.keys or {}).get("auth") or "").strip()
    if not p256dh or not auth_key:
        raise HTTPException(400, "Thiếu khóa p256dh hoặc auth")

    existing = db.scalar(select(PushSubscription).where(PushSubscription.endpoint == body.endpoint))
    if existing:
        existing.user_id = user.id
        existing.p256dh = p256dh
        existing.auth = auth_key
    else:
        db.add(
            PushSubscription(
                user_id=user.id,
                endpoint=body.endpoint,
                p256dh=p256dh,
                auth=auth_key,
            )
        )
    db.commit()
    return {"status": "ok"}


@router.post("/unsubscribe")
def unsubscribe_push(
    body: dict,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ep = str((body or {}).get("endpoint") or "").strip()
    if ep:
        sub = db.scalar(select(PushSubscription).where(PushSubscription.endpoint == ep, PushSubscription.user_id == user.id))
        if sub:
            db.delete(sub)
            db.commit()
    return {"status": "ok"}
