"""Engine to automatically generate competitive programming test cases using Groq AI."""

import json
import os
import re
import urllib.error
import urllib.request
from typing import Dict, List, Optional

try:
    from .config import GROQ_API_KEY as _DEFAULT_GROQ_API_KEY, GROQ_MODEL as _DEFAULT_GROQ_MODEL
except ImportError:
    try:
        from app.config import GROQ_API_KEY as _DEFAULT_GROQ_API_KEY, GROQ_MODEL as _DEFAULT_GROQ_MODEL
    except ImportError:
        _DEFAULT_GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
        _DEFAULT_GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")


def generate_tests_with_groq(
    statement_md: str,
    count: int = 5,
    custom_prompt: Optional[str] = None,
    api_key: Optional[str] = None,
) -> List[Dict]:
    """Generate test cases (input/output) from a problem statement using Groq API."""
    key = api_key or os.getenv("GROQ_API_KEY") or _DEFAULT_GROQ_API_KEY
    if not key:
        raise ValueError("Thiếu GROQ_API_KEY. Hãy cấu hình GROQ_API_KEY trên server.")

    if not statement_md or not statement_md.strip():
        raise ValueError("Đề bài trống. Vui lòng nhập đề bài trước khi tạo test.")

    count = max(1, min(count, 50))

    # Detect if user explicitly stated a count in custom_prompt
    if custom_prompt and custom_prompt.strip():
        m = re.search(r'(?:gen|tạo|sinh|lấy)\s*(\d+)\s*test', custom_prompt, re.IGNORECASE)
        if not m:
            m = re.search(r'(\d+)\s*test', custom_prompt, re.IGNORECASE)
        if m:
            try:
                extracted_count = int(m.group(1))
                if 1 <= extracted_count <= 50:
                    count = extracted_count
            except Exception:
                pass

    extra_instruction = f"\nYÊU CẦU ĐẶC BIỆT TỪ NGƯỜI DÙNG: {custom_prompt.strip()}" if custom_prompt and custom_prompt.strip() else ""

    prompt = f"""Bạn là một chuyên gia ra đề thi Tin học và Competitive Programming (HSG Quốc gia, VNOI, ICPC, Codeforces).
Nhiệm vụ của bạn là đọc và phân tích kỹ lưỡng đề bài toán dưới đây (hiểu rõ yêu cầu, định dạng dữ liệu vào, dữ liệu ra, các ràng buộc và giới hạn).
Sau đó, hãy sinh ra ĐÚNG CHÍNH XÁC {count} bộ test case (gồm input_data và expected_output) tuyệt đối chính xác 100%.

QUY TẮC BẮT BUỘC KHI SINH TEST:
1. SỐ LƯỢNG TEST BẮT BUỘC (QUAN TRỌNG):
   - Mảng "tests" trong JSON trả về PHẢI CÓ ĐÚNG CHÍNH XÁC {count} PHẦN TỬ.
   - TUYỆT ĐỐI KHÔNG sinh nhiều hơn {count} test và KHÔNG sinh ít hơn {count} test (không thừa, không thiếu dù chỉ 1 test).

2. ĐÚNG CHÍNH XÁC ĐỊNH DẠNG ĐẦU VÀO & ĐẦU RA:
   - input_data phải tuân thủ tuyệt đối cấu trúc đầu vào của đề bài (số lượng dòng, thứ tự các biến, dấu cách giữa các số).
   - expected_output phải tuân thủ tuyệt đối định dạng đầu ra của đề bài.
   - input_data và expected_output PHẢI là chuỗi thuần túy (literal string).
   - TUYỆT ĐỐI KHÔNG dùng biểu thức code (như phép cộng chuỗi +, hàm join, mảng [1]*1000...).

3. TÍNH CHÍNH XÁC CỦA ĐÁP ÁN:
   - expected_output của từng test case PHẢI ĐƯỢC TÍNH TOÁN CHÍNH XÁC 100% theo đúng thuật toán giải bài toán.

4. ĐA DẠNG CÁC TRƯỜNG HỢP & GIỚI HẠN KÍCH THƯỚC:
   - Test 1 (và Test 2 nếu có) nên là test ví dụ (sample) từ đề bài (is_sample = true).
   - Các test sau phải bao phủ các trường hợp biên đặc biệt:
     + Giá trị n hoặc các biến ở ngưỡng nhỏ nhất (ví dụ n = 1, n = 2, giá trị = 0 hoặc âm nếu có).
     + Các phần tử giống hệt nhau, mảng đã sắp xếp tăng/giảm, toàn số lẻ/chẵn,...
   - Với các subtask có số lượng phần tử lớn (như n = 10^5, 10^6): CHỈ chọn kích thước n vừa phải (ví dụ n từ 1 đến 50 hoặc tối đa 100 số) với giá trị phần tử lớn (như 10^6, 10^9) để kiểm tra thuật toán. TUYỆT ĐỐI KHÔNG sinh hàng vạn số trong 1 test case vì sẽ làm hỏng JSON.

5. ĐỊNH DẠNG ĐẦU RA:
   - Trả về DUY NHẤT một đối tượng JSON hợp lệ dạng {{"tests": [...]}}.
   - TUYỆT ĐỐI KHÔNG thêm bất kỳ văn bản hay giải thích nào trước hoặc sau JSON.
{extra_instruction}

ĐỀ BÀI:
---
{statement_md.strip()}
---

SCHEMA JSON TRẢ VỀ:
{{
  "tests": [
    {{
      "input_data": "7\\n3 6 8 5 3 5 7",
      "expected_output": "6",
      "is_sample": true,
      "note": "Test ví dụ mẫu trong đề"
    }},
    {{
      "input_data": "1\\n5",
      "expected_output": "0",
      "is_sample": false,
      "note": "Test biên n = 1"
    }}
  ]
}}
"""

    url = "https://api.groq.com/openai/v1/chat/completions"
    configured_model = os.getenv("GROQ_MODEL") or _DEFAULT_GROQ_MODEL or "openai/gpt-oss-120b"
    models_to_try = [
        configured_model,
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
    ]
    candidates = []
    for m in models_to_try:
        if m and "qwen" not in m.lower() and m not in candidates:
            candidates.append(m)

    last_error = "Không có phản hồi từ các model Groq"
    rate_limited_count = 0

    for model_name in candidates:
        payload = {
            "model": model_name,
            "messages": [
                {
                    "role": "user",
                    "content": prompt,
                }
            ],
            "temperature": 0.2,
            "max_tokens": 16384,
        }
        if "gpt-oss" in model_name:
            payload["reasoning_effort"] = "low"

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            },
        )

        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    choice = data["choices"][0]
                    text_response = choice.get("message", {}).get("content") or ""
                    if not text_response.strip() and choice.get("message", {}).get("reasoning"):
                        text_response = choice["message"]["reasoning"]

                    cleaned = text_response.strip()
                    if not cleaned:
                        break

                    if cleaned.startswith("```"):
                        lines = cleaned.splitlines()
                        if lines and lines[0].startswith("```"):
                            lines = lines[1:]
                        if lines and lines[-1].startswith("```"):
                            lines = lines[:-1]
                        cleaned = "\n".join(lines).strip()

                    start = cleaned.find("{")
                    end = cleaned.rfind("}")
                    if start != -1 and end != -1 and end > start:
                        cleaned = cleaned[start : end + 1]

                    result = None
                    for cand in [
                        cleaned,
                        re.sub(r"\\(?=[a-zA-Z])(?!(?:u[0-9a-fA-F]{4}))", r"\\\\", cleaned),
                        re.sub(r"\\(?![/\"\\])", r"\\\\", cleaned),
                    ]:
                        try:
                            result = json.loads(cand, strict=False)
                            if result:
                                break
                        except Exception:
                            pass

                    raw_tests = []
                    if isinstance(result, dict):
                        raw_tests = result.get("tests", [])
                    elif isinstance(result, list):
                        raw_tests = result

                    # Fallback regex extractor if direct JSON parse didn't get tests
                    if not raw_tests:
                        obj_pattern = re.compile(
                            r"\{\s*\"input_data\"\s*:\s*(\"(?:\\.|[^\"])*\")\s*,\s*\"expected_output\"\s*:\s*(\"(?:\\.|[^\"])*\")(?:[^{}]*?\"is_sample\"\s*:\s*(true|false))?(?:[^{}]*?\"note\"\s*:\s*(\"(?:\\.|[^\"])*\"))?\s*\}",
                            re.DOTALL,
                        )
                        for m in obj_pattern.finditer(cleaned):
                            try:
                                inp = json.loads(m.group(1), strict=False)
                                out = json.loads(m.group(2), strict=False)
                                is_samp = m.group(3) == "true" if m.group(3) else False
                                note = json.loads(m.group(4), strict=False) if m.group(4) else ""
                                raw_tests.append({
                                    "input_data": inp,
                                    "expected_output": out,
                                    "is_sample": is_samp,
                                    "note": note,
                                })
                            except Exception:
                                pass

                    if raw_tests:
                        parsed_tests = []
                        for t in raw_tests:
                            inp = str(t.get("input_data", "")).replace("\r\n", "\n").strip()
                            out = str(t.get("expected_output", "")).replace("\r\n", "\n").strip()
                            if inp or out:
                                parsed_tests.append({
                                    "input_data": inp,
                                    "expected_output": out,
                                    "is_sample": bool(t.get("is_sample", False)),
                                    "note": str(t.get("note", "")).strip(),
                                })

                        if parsed_tests:
                            if not any(t["is_sample"] for t in parsed_tests):
                                parsed_tests[0]["is_sample"] = True
                            # Trả về ĐÚNG CHÍNH XÁC số lượng test được yêu cầu (cắt nếu model sinh thừa)
                            return parsed_tests[:count]

                    last_error = f"Model {model_name} không trả về cấu trúc test case JSON hợp lệ."
                    break
            except urllib.error.HTTPError as e:
                error_body = ""
                try:
                    error_body = e.read().decode("utf-8", errors="replace")
                except Exception:
                    pass

                if e.code == 429:
                    rate_limited_count += 1
                    if attempt == 0:
                        import time
                        time.sleep(3.0)
                        continue
                    last_error = f"Model {model_name} bị giới hạn tốc độ (Rate Limit 429)."
                else:
                    last_error = f"Model {model_name} (HTTP {e.code}): {error_body or e.reason}"
                    break
            except Exception as e:
                last_error = f"Model {model_name}: {str(e)}"
                break

    if rate_limited_count > 0:
        raise RuntimeError(
            "Groq API đang tạm thời chạm giới hạn tốc độ (Rate Limit: 8.000 tokens/phút). "
            "Do vừa thực hiện tách đề PDF hoặc vừa tạo test trước đó, vui lòng đợi khoảng 10-15 giây rồi bấm 'Bắt đầu sinh test' lại nhé!"
        )

    raise RuntimeError(f"Lỗi khi sinh test bằng AI: {last_error}")
