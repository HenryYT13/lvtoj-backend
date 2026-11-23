"""Discord quick-moderation endpoints (signed action links + native Bot Interactions)."""

import html
from typing import Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from .. import config
from ..database import get_db
from ..discord_notify import verify_action_token
from ..models import Comment, User
from ..notify_service import push_notification

router = APIRouter(prefix="/api/discord", tags=["discord"])


def _execute_moderation(db: Session, action: str, target_id: int) -> Tuple[bool, str]:
    """Execute an approve/reject action on a pending user or comment. Returns (ok, message)."""
    if action == "approve_user":
        u = db.get(User, target_id)
        if not u:
            return False, "Không tìm thấy tài khoản (có thể đã bị xóa)."
        if u.is_approved:
            return True, f"Tài khoản `{u.username}` đã được duyệt từ trước."
        u.is_approved = True
        db.commit()
        push_notification(
            db,
            u.id,
            "🎉 Tài khoản đã được duyệt",
            "Chào mừng bạn đến với LVTOJ! Tài khoản của bạn đã được kích hoạt.",
            kind="approval",
            link="/problems",
        )
        return True, f"Đã duyệt tài khoản `{u.username}` thành công!"

    if action == "reject_user":
        u = db.get(User, target_id)
        if not u:
            return False, "Tài khoản không tồn tại hoặc đã bị xóa trước đó."
        if u.role == "admin":
            return False, "Không thể xóa tài khoản Admin."
        uname = u.username
        db.delete(u)
        db.commit()
        return True, f"Đã từ chối và xóa tài khoản `{uname}`."

    if action == "approve_comment":
        c = db.get(Comment, target_id)
        if not c:
            return False, "Không tìm thấy bình luận (có thể đã bị xóa)."
        if c.is_approved:
            return True, f"Bình luận #{c.id} đã được duyệt từ trước."
        c.is_approved = True
        db.commit()
        push_notification(
            db,
            c.user_id,
            "💬 Bình luận của bạn đã được duyệt",
            f"Bình luận của bạn ở bài #{c.problem_id} đã được hiển thị.",
            kind="approval",
            link=f"/problems/{c.problem_id}",
        )
        return True, f"Đã duyệt bình luận #{c.id} thành công!"

    if action == "reject_comment":
        c = db.get(Comment, target_id)
        if not c:
            return False, "Bình luận không tồn tại hoặc đã bị xóa trước đó."
        cid = c.id
        uid = c.user_id
        pid = c.problem_id
        db.delete(c)
        db.commit()
        push_notification(
            db,
            uid,
            "❌ Bình luận của bạn đã bị xóa",
            f"Quản trị viên đã từ chối bình luận của bạn ở bài #{pid}.",
            kind="approval",
            link=f"/problems/{pid}",
        )
        return True, f"Đã từ chối và xóa bình luận #{cid}."

    return False, "Hành động không hợp lệ."


@router.get("/action", response_class=HTMLResponse)
def discord_signed_action(token: str, db: Session = Depends(get_db)):
    """Execute a signed one-click moderation link from a Discord embed."""
    parsed = verify_action_token(token)
    if not parsed:
        return HTMLResponse(
            status_code=400,
            content=_render_result_html(False, "Liên kết không hợp lệ hoặc đã hết hạn."),
        )
    action, target_id = parsed
    ok, msg = _execute_moderation(db, action, target_id)
    return HTMLResponse(
        status_code=200 if ok else 404,
        content=_render_result_html(ok, msg),
    )


def _render_result_html(ok: bool, message: str) -> str:
    badge = "✅ Thành công" if ok else "⚠️ Thông báo"
    accent = "#10b981" if ok else "#f59e0b"
    safe_msg = html.escape(message)
    return f"""<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>LVTOJ Moderation</title>
  <style>
    body {{
      margin: 0; font-family: system-ui, -apple-system, sans-serif;
      background: #020617; color: #e2e8f0;
      display: flex; align-items: center; justify-content: center; min-height: 100vh;
    }}
    .card {{
      background: #0f172a; border: 1px solid #1e293b; border-radius: 12px;
      padding: 28px 32px; max-width: 440px; text-align: center;
      box-shadow: 0 20px 50px rgba(0,0,0,.5);
    }}
    .badge {{
      display: inline-block; padding: 4px 12px; border-radius: 999px;
      font-size: 13px; font-weight: 700; color: {accent};
      border: 1px solid {accent}55; background: {accent}1a; margin-bottom: 14px;
    }}
    p {{ font-size: 15px; line-height: 1.5; margin: 0 0 18px; }}
    a {{
      display: inline-block; padding: 8px 16px; border-radius: 8px;
      background: #0284c7; color: #fff; text-decoration: none; font-size: 13px; font-weight: 600;
    }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">{badge}</div>
    <p>{safe_msg}</p>
    <a href="{html.escape(config.PUBLIC_BASE_URL or '/')}">Về LVTOJ</a>
  </div>
</body>
</html>"""


def _verify_discord_signature(public_key_hex: str, signature_hex: str, timestamp: str, raw_body: bytes) -> bool:
    try:
        vk = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
        vk.verify(bytes.fromhex(signature_hex), timestamp.encode("utf-8") + raw_body)
        return True
    except (ValueError, InvalidSignature):
        return False


@router.post("/interactions")
async def discord_interactions(request: Request, db: Session = Depends(get_db)):
    """Discord Bot Interactions Endpoint (handles PING and native Approve/Reject buttons)."""
    if not config.DISCORD_PUBLIC_KEY:
        raise HTTPException(501, "DISCORD_PUBLIC_KEY is not configured")

    sig = request.headers.get("X-Signature-Ed25519", "")
    ts = request.headers.get("X-Signature-Timestamp", "")
    raw_body = await request.body()

    if not sig or not ts or not _verify_discord_signature(config.DISCORD_PUBLIC_KEY, sig, ts, raw_body):
        raise HTTPException(401, "Invalid request signature")

    payload = await request.json()
    itype = payload.get("type")

    # Discord URL verification PING
    if itype == 1:
        return JSONResponse({"type": 1})

    # MESSAGE_COMPONENT (button click)
    if itype == 3:
        actor = payload.get("member", {}).get("user") or payload.get("user") or {}
        actor_id = str(actor.get("id", ""))
        if config.DISCORD_PING_USER_ID and actor_id != config.DISCORD_PING_USER_ID:
            return JSONResponse({
                "type": 4,
                "data": {"content": "⛔ Bạn không có quyền duyệt.", "flags": 64},
            })

        custom_id = (payload.get("data") or {}).get("custom_id", "")
        parts = custom_id.split(":")
        if len(parts) != 3 or parts[0] != "lvtoj":
            return JSONResponse({
                "type": 4,
                "data": {"content": "⚠️ Nút không hợp lệ.", "flags": 64},
            })

        action, target_str = parts[1], parts[2]
        try:
            target_id = int(target_str)
        except ValueError:
            return JSONResponse({"type": 4, "data": {"content": "⚠️ ID không hợp lệ.", "flags": 64}})

        ok, msg = _execute_moderation(db, action, target_id)
        embeds = (payload.get("message") or {}).get("embeds") or []
        if embeds:
            embed = dict(embeds[0])
            embed["color"] = 0x10B981 if "approve" in action and ok else (0xEF4444 if ok else 0xF59E0B)
            fields = [f for f in (embed.get("fields") or []) if f.get("name") != "Trạng thái"]
            fields.append({"name": "Kết quả duyệt", "value": msg, "inline": False})
            embed["fields"] = fields[:25]
            return JSONResponse({
                "type": 7,
                "data": {"embeds": [embed], "components": []},
            })

        return JSONResponse({"type": 7, "data": {"content": msg, "components": []}})

    return JSONResponse({"type": 4, "data": {"content": "Unsupported interaction", "flags": 64}})
