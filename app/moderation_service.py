"""Content moderation service for LVTOJ.
Prioritizes on-premise token-based heuristic to avoid false positives (Scunthorpe problem)
and ensures user data privacy under Decree 13/2023/ND-CP (no data sent to external AI by default).
"""

import os
import re
from typing import Tuple

# Unambiguous standalone vulgar words (exact word boundary match)
_STANDALONE_VULGAR = {
    "dm", "dmm", "dcm", "vcl", "vkl", "clgt", "vl",
    "lon", "lồn", "cac", "cặc", "buoi", "buồi",
    "dit", "địt", "chich", "chịch", "deo", "đéo", "dech", "đếch",
    "fuck", "shit", "bitch", "pussy", "dick"
}

# Compound toxic phrases
_COMPOUND_VULGAR = [
    r"chó\s*đẻ", r"óc\s*chó", r"thủ\s*dâm", r"gái\s*gọi",
    r"tài\s*xỉu", r"cờ\s*bạc", r"lô\s*đề", r"nhà\s*cái",
    r"kubet", r"thabet", r"casino"
]


def check_local_safe_heuristic(text: str) -> Tuple[bool, str]:
    """Token-based check to avoid false positives on everyday words (e.g. 'ví dụ', 'buổi học', 'giáo dục')."""
    low = (text or "").lower().strip()
    if not low:
        return True, ""

    # 1. Check compound vulgar phrases with boundary
    for pat in _COMPOUND_VULGAR:
        m = re.search(r"\b" + pat + r"\b", low)
        if m:
            return False, f"Chứa cụm từ không phù hợp ('{m.group(0).strip()}')"

    # 2. Tokenize words with boundary (supports Vietnamese diacritics and alphanumeric)
    words = re.findall(r"[a-zA-Zà-ỹÀ-Ỹ0-9_-]+", low)
    for raw_w in words:
        # Normalize separators like underscores or dashes
        sub_tokens = re.split(r"[-_]+", raw_w)
        for t in sub_tokens:
            t = t.strip()
            if t in _STANDALONE_VULGAR:
                return False, f"Chứa từ ngữ không phù hợp ('{t}')"

    return True, ""


def moderate_content(text: str, content_type: str = "văn bản") -> Tuple[bool, str]:
    """Moderate text safely. Runs 100% on-premise by default to protect student privacy.

    Returns:
        (is_clean: bool, reason: str)
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return True, ""

    # Always run on-premise local check first (0ms, 0 external data transfer)
    is_clean, reason = check_local_safe_heuristic(cleaned)
    if not is_clean:
        return False, reason

    # Optional: Only call external AI if explicitly enabled in configuration
    enable_external = os.getenv("ENABLE_EXTERNAL_AI_MODERATION", "false").lower() in ("true", "1", "yes")
    if not enable_external:
        return True, ""

    # If external AI is opted-in, call Groq with strict timeout
    try:
        import json
        import urllib.request
        groq_key = (os.getenv("GROQ_API_KEY", "").split(",")[0] or "").strip()
        if not groq_key:
            return True, ""

        url = "https://api.groq.com/openai/v1/chat/completions"
        payload = {
            "model": "qwen/qwen3.8-27b",
            "messages": [
                {
                    "role": "system",
                    "content": f"Kiểm duyệt {content_type} học đường. Trả về JSON: {{\"pass\": true}} hoặc {{\"pass\": false, \"reason\": \"...\"}}."
                },
                {"role": "user", "content": f'Văn bản: "{cleaned}"'}
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 40,
            "temperature": 0.0,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            parsed = json.loads(data["choices"][0]["message"].get("content", "{}"))
            if not parsed.get("pass", True):
                return False, str(parsed.get("reason", "Từ ngữ chưa phù hợp"))
    except Exception:
        # On any network or AI error, fall back safely to local result
        pass

    return True, ""
