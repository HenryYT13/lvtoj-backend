"""Content moderation service for LVTOJ.
Prioritizes on-premise token-based heuristic to avoid false positives (Scunthorpe problem)
and provides on-demand Groq AI username scanning with secured, masked API key handling.
"""

import hashlib
import json
import os
import re
import threading
import urllib.error
import urllib.request
from typing import List, Tuple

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

_groq_scan_idx = 0
_scan_lock = threading.Lock()


def _get_groq_keys() -> List[str]:
    raw = os.getenv("GROQ_API_KEY", "")
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if not keys:
        single = os.getenv("GROQ_API_KEY")
        if single:
            keys = [single.strip()]
    return keys


def _get_rotated_keys(keys: List[str]) -> List[str]:
    global _groq_scan_idx
    if not keys:
        return []
    with _scan_lock:
        start = _groq_scan_idx % len(keys)
        _groq_scan_idx = (_groq_scan_idx + 1) % len(keys)
    return keys[start:] + keys[:start]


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
    """Moderate text safely. Runs 100% on-premise by default to protect student privacy."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True, ""

    # Always run on-premise local check first (0ms, 0 external data transfer)
    is_clean, reason = check_local_safe_heuristic(cleaned)
    return is_clean, reason


def check_username_with_groq_ai(username: str) -> Tuple[bool, str]:
    """Explicitly call Groq AI to check an individual username on-demand.
    Secures API keys by masking (gsk_...***) and computing SHA-256 fingerprint in logs.
    """
    clean = (username or "").strip()
    if not clean:
        return True, "Trống"

    # Fast heuristic first
    is_clean, reason = check_local_safe_heuristic(clean)
    if not is_clean:
        return False, reason

    groq_keys = _get_groq_keys()
    if not groq_keys:
        return True, "Hợp lệ (bộ lọc nội bộ)"

    url = "https://api.groq.com/openai/v1/chat/completions"
    prompt = (
        "Bạn là AI chuyên gia kiểm duyệt tên người dùng (username) tiếng Việt cho hệ thống giáo dục học sinh LVTOJ.\n"
        "Nhiệm vụ: Phát hiện các username vi phạm thuần phong mỹ tục, chửi thề, tục tĩu, 18+, lăng mạ, kể cả viết tắt, viết không dấu (ví dụ: du ma may, dmm, dcm, đụ, lồn, buồi, cặc, vcl, vkl, dit me, đm, v.v.).\n"
        "BẮT BUỘC trả về DUY NHẤT một JSON hợp lệ dạng: {\"pass\": true} nếu lành mạnh, hoặc {\"pass\": false, \"reason\": \"lý do vi phạm\"} nếu vi phạm."
    )

    for raw_key in _get_rotated_keys(groq_keys):
        # Mask API key in all internal tracking/logging
        masked_key = f"{raw_key[:8]}...{raw_key[-4:]}"
        key_fingerprint = hashlib.sha256(raw_key.encode()).hexdigest()[:12]

        payload = {
            "model": "qwen/qwen3.8-27b",
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": f'Kiểm tra username: "{clean}"'},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 50,
            "temperature": 0.0,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {raw_key}",
                "Content-Type": "application/json",
                "User-Agent": "curl/8.7.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                res = json.loads(data["choices"][0]["message"].get("content", "{}"))
                is_pass = bool(res.get("pass", True))
                reason = str(res.get("reason", "Hợp lệ")).strip()
                return is_pass, reason
        except Exception as e:
            # Masked error log protecting the key
            print(f"[Groq AI Scan] Key {masked_key} (SHA256: {key_fingerprint}) unavailable: {e}")
            continue

    return True, "Hợp lệ"
