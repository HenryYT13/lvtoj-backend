"""Asynchronous (fire-and-forget) Discord webhook notifications for LVTOJ user activities."""

import json
import logging
import threading
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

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


def notify_discord(
    title: str,
    description: str = "",
    *,
    color: int = 0x38BDF8,
    fields: Optional[List[Dict[str, Any]]] = None,
    footer: str = "LVTOJ Activity",
) -> None:
    """Send a Discord webhook embed in a background daemon thread, pinging the configured user."""
    webhook_url = config.DISCORD_WEBHOOK_URL
    if not webhook_url:
        return

    ping_id = config.DISCORD_PING_USER_ID
    content = f"<@{ping_id}>" if ping_id else None

    embed: Dict[str, Any] = {
        "title": title[:256],
        "color": color,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": footer},
    }
    if description:
        embed["description"] = description[:4000]
    if fields:
        embed["fields"] = [
            {
                "name": str(f.get("name", ""))[:256],
                "value": str(f.get("value", "-"))[:1024] or "-",
                "inline": bool(f.get("inline", True)),
            }
            for f in fields[:25]
        ]

    payload: Dict[str, Any] = {"embeds": [embed]}
    if content:
        payload["content"] = content
        payload["allowed_mentions"] = {"users": [ping_id]}

    data = json.dumps(payload).encode("utf-8")

    def _send() -> None:
        try:
            req = urllib.request.Request(
                webhook_url,
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "LVTOJ-Notifier/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5):
                pass
        except Exception as exc:
            logger.debug("Discord webhook send failed: %s", exc)

    threading.Thread(target=_send, daemon=True).start()
