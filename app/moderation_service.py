"""Content moderation service powered by Groq LPU (lightweight, minimal token consumption).
Used to evaluate usernames and comments, auto-banning users who violate academic standards.
"""

import json
import os
import re
import threading
import urllib.error
import urllib.request
from typing import List, Tuple

_MODERATION_MODEL = "qwen/qwen3.8-27b"
_FALLBACK_MODELS = ["openai/gpt-oss-safeguard-20b", "openai/gpt-oss-20b"]

_LOCAL_BAD_WORDS = [
    r"\bdmm?\b", r"\bđm\b", r"\bdcm\b", r"\bclgt\b", r"\bvcl\b", r"\bvkl\b",
    r"\blồn\b", r"\bcặc\b", r"\bbuồi\b", r"\bđụ\b", r"\bđịt\b", r"\bchịch\b",
    r"\bđéo\b", r"\bđếch\b", r"\bđĩ\b", r"\bphò\b", r"\bóc\s*chó\b", r"\bchó\s*đẻ\b",
    r"\bthủ\s*dâm\b", r"\bgái\s*gọi\b", r"\bporn\b", r"\bsex\b", r"\bcasino\b",
    r"\bkubet\b", r"\bthabet\b", r"\btài\s*xỉu\b", r"\blô\s*đề\b", r"\bfuck\b",
    r"\bshit\b", r"\bbitch\b", r"\bdick\b", r"\bpussy\b"
]
_BAD_PATTERN = re.compile("|".join(_LOCAL_BAD_WORDS), re.I)

_groq_mod_key_idx = 0
_mod_key_lock = threading.Lock()


def _get_groq_keys() -> List[str]:
    raw = os.getenv("GROQ_API_KEY", "")
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if not keys:
        # Fallback to single key if any
        single = os.getenv("GROQ_API_KEY")
        if single:
            keys = [single.strip()]
    return keys


def _get_rotated_keys(keys: List[str]) -> List[str]:
    global _groq_mod_key_idx
    if not keys:
        return []
    with _mod_key_lock:
        start = _groq_mod_key_idx % len(keys)
        _groq_mod_key_idx = (_groq_mod_key_idx + 1) % len(keys)
    return keys[start:] + keys[:start]


def check_fast_local_heuristic(text: str) -> Tuple[bool, str]:
    """Check common profanities instantly without consuming API tokens."""
    # Replace punctuation and underscores with spaces for boundary detection
    normalized = re.sub(r"[_.\-/@#$%^&*()+=\[\]{}|\\:;\"'<>,?~`!]+", " ", text)
    m = _BAD_PATTERN.search(normalized)
    if m:
        return False, f"Chứa từ ngữ không phù hợp ('{m.group(0).strip()}')"
    return True, ""


def moderate_content(text: str, content_type: str = "văn bản") -> Tuple[bool, str]:
    """Moderate text (username or comment) using lightweight Groq LPU with fast local fallback.

    Returns:
        (is_clean: bool, reason: str)
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return True, ""

    # 1. Fast local check (0ms, 0 tokens)
    local_ok, local_reason = check_fast_local_heuristic(cleaned)
    if not local_ok:
        return False, local_reason

    # 2. Call Groq with minimal tokens (< 30 tokens prompt + output)
    groq_keys = _get_groq_keys()
    if not groq_keys:
        # If no Groq keys, accept if local heuristic passed
        return True, ""

    prompt = (
        f"Bạn là hệ thống AI kiểm duyệt nội dung của trang web giáo dục Online Judge học sinh (LVTOJ).\n"
        f"Nhiệm vụ: Đánh giá xem {content_type} có vi phạm chuẩn mực văn hóa học đường hay không.\n"
        f"Vi phạm gồm:\n"
        f"- Tên hoặc nội dung thô tục, chửi thề (kể cả tiếng Việt viết tắt/nói lái như dmm, dcm, vcl, vl, cl, lồn, cặc, buồi, đụ, địt, đéo...).\n"
        f"- Xúc phạm cá nhân, bắt nạt, thóa mạ người khác hoặc giáo viên/admin.\n"
        f"- Đồi trụy 18+, nội dung khiêu dâm.\n"
        f"- Quảng cáo cờ bạc, cá độ, lô đề, lừa đảo, phát tán mã độc.\n"
        f"- Chống phá Nhà nước, vi phạm pháp luật.\n\n"
        f"Trả về DUY NHẤT một JSON theo đúng định dạng:\n"
        f'{{"pass": true}} nếu nội dung trong sáng, hợp lệ.\n'
        f'{{"pass": false, "reason": "Lý do ngắn gọn"}} nếu vi phạm.'
    )

    models_to_try = [_MODERATION_MODEL] + _FALLBACK_MODELS
    url = "https://api.groq.com/openai/v1/chat/completions"

    for current_key in _get_rotated_keys(groq_keys):
        for model in models_to_try:
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": f'Kiểm tra {content_type}: "{cleaned}"'},
                ],
                "response_format": {"type": "json_object"},
                "max_tokens": 60,
                "temperature": 0.0,
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {current_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                },
            )

            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    content_str = data["choices"][0]["message"].get("content", "").strip()
                    parsed = json.loads(content_str)
                    is_pass = bool(parsed.get("pass", True))
                    reason = str(parsed.get("reason", "Nội dung vi phạm tiêu chuẩn cộng đồng")).strip()
                    if not is_pass:
                        return False, reason
                    return True, ""
            except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError, Exception) as e:
                # If rate-limited or error, rotate to next key/model
                continue

    # If all Groq calls failed or timed out, default to local heuristic result
    return True, ""
