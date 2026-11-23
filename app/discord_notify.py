"""Asynchronous (fire-and-forget) Discord notifications and signed moderation actions for LVTOJ."""

import base64
import hashlib
import hmac
import json
import logging
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import config

logger = logging.getLogger(__name__)


def format_user_label(user: Any) -> str:
    """Return a readable user label from a User ORM object or None."""
    if not user:
        return "Khách"
    username = getattr(user, "username", "") or "?"
    display = getattr(user, "display_name", None)
    if display and display.strip() and display.strip() != username:
        return f"{display.strip()} (`{username}`)"
    return f"`{username}`"


def make_action_token(action: str, target_id: int, expires_in: int = 7 * 86400) -> str:
    """Create an HMAC-SHA256 signed token for one-click moderation links."""
    exp = int(time.time()) + expires_in
    payload = f"{action}:{target_id}:{exp}".encode("utf-8")
    sig = hmac.new(config.SECRET_KEY.encode("utf-8"), payload, hashlib.sha256).digest()
    raw = payload + b"." + base64.urlsafe_b64encode(sig)
    return base64.urlsafe_b64encode(raw).decode("ascii")


def verify_action_token(token: str) -> Optional[Tuple[str, int]]:
    """Verify an HMAC-SHA256 signed moderation token and return (action, target_id)."""
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        payload, sig_b64 = raw.rsplit(b".", 1)
        expected_sig = hmac.new(config.SECRET_KEY.encode("utf-8"), payload, hashlib.sha256).digest()
        given_sig = base64.urlsafe_b64decode(sig_b64)
        if not hmac.compare_digest(expected_sig, given_sig):
            return None
        action, target_str, exp_str = payload.decode("utf-8").split(":", 2)
        if int(time.time()) > int(exp_str):
            return None
        return action, int(target_str)
    except Exception:
        return None


def build_moderation_links(approve_action: str, reject_action: str, target_id: int) -> str:
    """Build clickable Markdown approve/reject links for Discord embeds."""
    base = config.PUBLIC_BASE_URL
    if not base:
        return ""
    t_ok = urllib.parse.quote(make_action_token(approve_action, target_id), safe="")
    t_no = urllib.parse.quote(make_action_token(reject_action, target_id), safe="")
    return f"[✅ Duyệt]({base}/api/discord/action?token={t_ok})  •  [❌ Từ chối / Xóa]({base}/api/discord/action?token={t_no})"


def build_moderation_components(approve_action: str, reject_action: str, target_id: int) -> List[Dict[str, Any]]:
    """Build native Discord button components (used when DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID are set)."""
    return [
        {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 3,
                    "label": "✅ Duyệt",
                    "custom_id": f"lvtoj:{approve_action}:{target_id}",
                },
                {
                    "type": 2,
                    "style": 4,
                    "label": "❌ Từ chối / Xóa",
                    "custom_id": f"lvtoj:{reject_action}:{target_id}",
                },
            ],
        }
    ]


def notify_discord(
    title: str,
    description: str = "",
    *,
    color: int = 0x38BDF8,
    fields: Optional[List[Dict[str, Any]]] = None,
    footer: str = "LVTOJ Activity",
    moderation: Optional[Tuple[str, str, int]] = None,
) -> None:
    """Send a Discord notification (Bot API with native buttons if configured, else Webhook with signed links)."""
    use_bot = bool(config.DISCORD_BOT_TOKEN and config.DISCORD_CHANNEL_ID)
    webhook_url = config.DISCORD_WEBHOOK_URL
    if not use_bot and not webhook_url:
        return

    ping_id = config.DISCORD_PING_USER_ID
    content = f"<@{ping_id}>" if ping_id else None

    embed_fields = list(fields or [])
    components: Optional[List[Dict[str, Any]]] = None

    if moderation:
        approve_action, reject_action, target_id = moderation
        if use_bot:
            components = build_moderation_components(approve_action, reject_action, target_id)
        else:
            links = build_moderation_links(approve_action, reject_action, target_id)
            if links:
                embed_fields.append({"name": "Hành động nhanh", "value": links, "inline": False})

    embed: Dict[str, Any] = {
        "title": title[:256],
        "color": color,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": footer},
    }
    if description:
        embed["description"] = description[:4000]
    if embed_fields:
        embed["fields"] = [
            {
                "name": str(f.get("name", ""))[:256],
                "value": str(f.get("value", "-"))[:1024] or "-",
                "inline": bool(f.get("inline", True)),
            }
            for f in embed_fields[:25]
        ]

    payload: Dict[str, Any] = {"embeds": [embed]}
    if content:
        payload["content"] = content
        payload["allowed_mentions"] = {"users": [ping_id]}
    if components:
        payload["components"] = components

    data = json.dumps(payload).encode("utf-8")

    def _send() -> None:
        try:
            if use_bot:
                url = f"https://discord.com/api/v10/channels/{config.DISCORD_CHANNEL_ID}/messages"
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bot {config.DISCORD_BOT_TOKEN}",
                    "User-Agent": "LVTOJ-Notifier/1.0",
                }
                req = urllib.request.Request(url, data=data, headers=headers, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=5):
                        return
                except Exception as bot_exc:
                    logger.warning("Discord Bot send failed (%s), falling back to webhook", bot_exc)
                    if not webhook_url:
                        return
                    # Rebuild payload without components and with signed links if moderation was requested
                    fb_fields = list(fields or [])
                    if moderation:
                        links = build_moderation_links(*moderation)
                        if links:
                            fb_fields.append({"name": "Hành động nhanh", "value": links, "inline": False})
                    fb_embed = dict(embed)
                    if fb_fields:
                        fb_embed["fields"] = [
                            {
                                "name": str(f.get("name", ""))[:256],
                                "value": str(f.get("value", "-"))[:1024] or "-",
                                "inline": bool(f.get("inline", True)),
                            }
                            for f in fb_fields[:25]
                        ]
                    fb_payload = {k: v for k, v in payload.items() if k != "components"}
                    fb_payload["embeds"] = [fb_embed]
                    fb_req = urllib.request.Request(
                        webhook_url,
                        data=json.dumps(fb_payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "User-Agent": "LVTOJ-Notifier/1.0"},
                        method="POST",
                    )
                    with urllib.request.urlopen(fb_req, timeout=5):
                        return
            else:
                req = urllib.request.Request(
                    webhook_url,
                    data=data,
                    headers={"Content-Type": "application/json", "User-Agent": "LVTOJ-Notifier/1.0"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5):
                    return
        except Exception as exc:
            logger.debug("Discord notify send failed: %s", exc)

    threading.Thread(target=_send, daemon=True).start()
