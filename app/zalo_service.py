import logging
import re
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .models import User

logger = logging.getLogger("LVTOJ.ZaloBot")


async def send_zalo_message(chat_id: str, text: str) -> bool:
    """Send a message to a Zalo user/chat using python-zalo-bot."""
    token = getattr(config, "ZALO_BOT_TOKEN", "") or ""
    if not token:
        logger.warning(f"[ZaloBot] Cannot send message: ZALO_BOT_TOKEN not configured. Message intended for {chat_id}: {text}")
        return False

    try:
        from zalo_bot import Bot

        bot = Bot(token=token)
        await bot.send_message(chat_id=str(chat_id).strip(), text=text)
        logger.info(f"[ZaloBot] Successfully sent message to chat_id={chat_id}")
        return True
    except Exception as e:
        logger.error(f"[ZaloBot] Error sending message to {chat_id}: {e}")
        return False


async def handle_zalo_webhook_payload(payload: dict, db: Session) -> dict:
    """Process incoming webhook update from Zalo Bot.
    
    Supports:
    - /link <CODE>: Links the sender's Zalo Chat ID to their LVTOJ user account.
    - /unlink: Unlinks Zalo 2FA from the LVTOJ user account.
    - /start or /help: Sends instructions.
    """
    # Extract message data from payload
    # Zalo update format: {"message": {"chat": {"id": ...}, "text": ...}, ...}
    message = payload.get("message") or payload.get("event") or payload
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id") or message.get("sender", {}).get("id") or message.get("from", {}).get("id") or "").strip()
    raw_text = str(message.get("text") or message.get("content") or "").strip()

    if not chat_id:
        return {"status": "ignored", "reason": "no_chat_id"}

    if not raw_text:
        return {"status": "ignored", "reason": "no_text"}

    logger.info(f"[ZaloBot Webhook] Received from {chat_id}: {raw_text}")

    # 1. Handle /link <CODE>
    link_match = re.search(r"^/link\s+([A-Za-z0-9\-_]+)", raw_text, re.IGNORECASE)
    if link_match:
        code = link_match.group(1).strip().upper()
        user = db.scalar(select(User).where(User.zalo_link_code == code))
        if not user:
            await send_zalo_message(
                chat_id,
                f"❌ Mã liên kết '{code}' không hợp lệ hoặc đã hết hạn. Vui lòng mở trang Cài đặt -> Bảo mật trên LVTOJ để lấy mã mới.",
            )
            return {"status": "error", "reason": "invalid_code"}

        user.zalo_chat_id = chat_id
        user.zalo_link_code = None
        user.zalo_2fa_enabled = True
        user.two_factor_enabled = True
        db.commit()

        await send_zalo_message(
            chat_id,
            f"🎉 Chúc mừng @{user.username}!\n"
            f"Bạn đã liên kết Zalo thành công với tài khoản LVTOJ.\n"
            f"Từ bây giờ, hệ thống sẽ gửi mã OTP xác thực đăng nhập 2FA trực tiếp qua tin nhắn Zalo này để bảo vệ tài khoản của bạn.",
        )
        return {"status": "linked", "username": user.username, "chat_id": chat_id}

    # 2. Handle /unlink
    if raw_text.lower().startswith("/unlink"):
        user = db.scalar(select(User).where(User.zalo_chat_id == chat_id))
        if not user:
            await send_zalo_message(chat_id, "ℹ️ Zalo của bạn hiện chưa liên kết với tài khoản LVTOJ nào.")
            return {"status": "not_linked"}

        user.zalo_chat_id = None
        user.zalo_2fa_enabled = False
        user.two_factor_enabled = bool(user.totp_enabled)
        db.commit()

        await send_zalo_message(chat_id, f"✅ Đã hủy liên kết Zalo 2FA khỏi tài khoản @{user.username}.")
        return {"status": "unlinked", "username": user.username}

    # 3. Handle /start or /help
    if raw_text.lower().startswith("/start") or raw_text.lower().startswith("/help"):
        await send_zalo_message(
            chat_id,
            "👋 Xin chào! Đây là Bot xác thực 2 bước (2FA) chính thức của LVTOJ (Lê Văn Tám Online Judge).\n\n"
            "📌 Hướng dẫn liên kết 2FA:\n"
            "1. Đăng nhập vào LVTOJ (https://oj.thetechdude.io.vn)\n"
            "2. Vào mục Cài đặt ⚙️ -> Bảo mật 🔐 -> Xác thực hai bước\n"
            "3. Bấm 'Liên kết Zalo Bot' để nhận mã liên kết\n"
            "4. Gửi tin nhắn cho Bot theo cú pháp: /link <MÃ_CỦA_BẠN>\n\n"
            "Sau khi liên kết, mỗi khi đăng nhập bạn sẽ nhận được mã OTP 6 số qua Zalo này.",
        )
        return {"status": "help_sent"}

    return {"status": "unhandled", "text": raw_text}
