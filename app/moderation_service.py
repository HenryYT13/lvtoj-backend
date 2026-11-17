"""Content moderation service for LVTOJ.
Token-based heuristic running locally on the server to avoid false positives (Scunthorpe problem).
Moderates student comments and usernames locally without external network calls.
Note: Problem extraction and testcase generation (testgen/pdf2md) use external AI APIs (Groq/DeepSeek)
for teacher-uploaded problem statements.
"""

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
        sub_tokens = re.split(r"[-_]+", raw_w)
        for t in sub_tokens:
            t = t.strip()
            if t in _STANDALONE_VULGAR:
                return False, f"Chứa từ ngữ không phù hợp ('{t}')"

    return True, ""


def moderate_content(text: str, content_type: str = "văn bản") -> Tuple[bool, str]:
    """Moderate text safely. Runs locally on the server without external network calls to protect student privacy."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True, ""

    # Always run local server check (0ms, 0 external data transfer)
    is_clean, reason = check_local_safe_heuristic(cleaned)
    return is_clean, reason
