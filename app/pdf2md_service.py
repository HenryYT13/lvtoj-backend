"""Engine to convert Vietnamese / CP contest PDFs into clean <Problem>.md files with Markdown and LaTeX."""

import json
import os
import re
import threading
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Tuple

import pypdf

_groq_pdf_key_idx = 0
_pdf_key_lock = threading.Lock()

def _get_rotated_keys(keys: List[str]) -> List[str]:
    global _groq_pdf_key_idx
    if not keys:
        return []
    with _pdf_key_lock:
        start_idx = _groq_pdf_key_idx % len(keys)
        _groq_pdf_key_idx += 1
    return keys[start_idx:] + keys[:start_idx]

try:
    from .config import (
        GROQ_API_KEY as _DEFAULT_GROQ_API_KEY,
        GROQ_MODEL as _DEFAULT_GROQ_MODEL,
        DEEPSEEK_API_KEY as _DEFAULT_DEEPSEEK_API_KEY,
        DEEPSEEK_BASE_URL as _DEFAULT_DEEPSEEK_BASE_URL,
        DEEPSEEK_MODEL as _DEFAULT_DEEPSEEK_MODEL,
    )
except ImportError:
    try:
        from app.config import (
            GROQ_API_KEY as _DEFAULT_GROQ_API_KEY,
            GROQ_MODEL as _DEFAULT_GROQ_MODEL,
            DEEPSEEK_API_KEY as _DEFAULT_DEEPSEEK_API_KEY,
            DEEPSEEK_BASE_URL as _DEFAULT_DEEPSEEK_BASE_URL,
            DEEPSEEK_MODEL as _DEFAULT_DEEPSEEK_MODEL,
        )
    except ImportError:
        _DEFAULT_GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
        _DEFAULT_GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
        _DEFAULT_DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
        _DEFAULT_DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://1gw.gwai.cloud/v1")
        _DEFAULT_DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4.1-flash")

# Common Unicode math symbols to normalize
MATH_TRANSLATIONS = str.maketrans({
    "𝑎": "a", "𝑏": "b", "𝑐": "c", "𝑑": "d", "𝑒": "e", "𝑓": "f", "𝑔": "g", "ℎ": "h",
    "𝑖": "i", "𝑗": "j", "𝑘": "k", "𝑙": "l", "𝑚": "m", "𝑛": "n", "𝑜": "o", "𝑝": "p",
    "𝑞": "q", "𝑟": "r", "𝑠": "s", "𝑡": "t", "𝑢": "u", "𝑣": "v", "𝑤": "w", "𝑥": "x",
    "𝑦": "y", "𝑧": "z",
    "𝐴": "A", "𝐵": "B", "𝐶": "C", "𝐷": "D", "𝐸": "E", "𝐹": "F", "𝐺": "G", "𝐻": "H",
    "𝐼": "I", "𝐽": "J", "𝐾": "K", "𝐿": "L", "𝑀": "M", "𝑁": "N", "𝑂": "O", "𝑃": "P",
    "𝑄": "Q", "𝑅": "R", "𝑆": "S", "𝑇": "T", "𝑈": "U", "𝑉": "V", "𝑊": "W", "𝑋": "X",
    "𝑌": "Y", "𝑍": "Z",
})

POWERS_OF_10 = [18, 15, 14, 12, 10, 9, 8, 7, 6, 5, 4, 3, 2]


def clean_pdf_noise(text: str) -> str:
    """Remove footer artifacts, page numbers, and repetitive noise while keeping contest metadata."""
    lines = text.split("\n")
    cleaned = []
    for line in lines:
        stripped = line.strip()
        # Drop standalone page numbers e.g. "1", "2", "3", "4"
        if re.search(r"^\d{1,3}$", stripped):
            continue
        # Drop page numbers e.g. "Trang 1/4", "Trang 1 / 6", "Page 2"
        if re.search(r"^(?:Trang|Page)\s*\d+\s*(?:/\s*\d+)?\s*$", stripped, re.I):
            continue
        # Drop student info and exam proctor instructions (keep contest title, subject, year, province)
        if re.search(r"^Thời\s*gian\s*làm\s*bài:.*", stripped, re.I):
            continue
        if re.search(r"^\(Đề\s*thi\s*này\s*có\s*\d+\s*trang\)", stripped, re.I):
            continue
        if re.search(r"^Họ,\s*tên\s*thí\s*sinh:.*", stripped, re.I):
            continue
        if re.search(r"^Thí\s*sinh\s*không\s*được\s*sử\s*dụng\s*tài\s*liệu.*", stripped, re.I):
            continue
        if re.search(r"^Giám\s*thị\s*không\s*giải\s*thích\s*gì\s*thêm.*", stripped, re.I):
            continue
        if re.search(r"^\*\s*Đề gõ lại bởi", stripped, re.I):
            continue
        if re.search(r"^[-–—]{2,}\s*(?:HẾT|HET)\s*[-–—]{2,}$", stripped, re.I):
            continue
        cleaned.append(line)
    return "\n".join(cleaned)


def strip_student_pii(text: str) -> str:
    """Scrub student/candidate personal identifiable information before any LLM processing."""
    # Strip candidate/author lines e.g. "Họ và tên thí sinh: ...", "Học sinh thực hiện bài làm: ...", "Người ra đề: ..."
    text = re.sub(
        r"(?im)^\s*(?:Họ\s*(?:và|và\s*tên|,\s*tên)?\s*thí\s*sinh|Họ\s*và\s*tên|Họ\s*tên|Tên\s*học\s*sinh|Thí\s*sinh|Học\s*sinh\s*thực\s*hiện\s*bài\s*làm|Người\s*ra\s*đề|Giáo\s*viên\s*ra\s*đề)\s*[:：].*$",
        "",
        text,
    )
    # Strip SBD / số báo danh
    text = re.sub(r"(?im)^\s*(?:Số\s*báo\s*danh|SBD)\s*[:：].*$", "", text)
    # Strip room / council / school / class info
    text = re.sub(r"(?im)^\s*(?:Phòng\s*thi|Hội\s*đồng\s*coi\s*thi|Hội\s*đồng\s*thi|Giám\s*thị\s*\d?|Chữ\s*ký\s*của\s*giám\s*thị)\s*[:：].*$", "", text)

    # Strip table rows when a table header contains PII columns (Họ tên / Họ và tên / SBD / Số báo danh)
    lines = text.splitlines()
    filtered_lines = []
    in_pii_table = False
    for line in lines:
        if "|" in line:
            cols = [c.strip().lower() for c in line.split("|")]
            is_pii_header = any(
                re.search(r"^(?:họ\s*(?:và\s*)?tên|sbd|số\s*báo\s*danh|thí\s*sinh)$", c)
                for c in cols
            )
            if is_pii_header:
                in_pii_table = True
                continue
            if in_pii_table:
                continue
        else:
            in_pii_table = False
        filtered_lines.append(line)
    text = "\n".join(filtered_lines)
    if text and not text.endswith("\n"):
        text += "\n"

    # Redact raw email addresses or phone numbers if any
    text = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[EMAIL_REDACTED]", text)
    text = re.sub(r"\b0(?:\d[\s.\-]?){8,9}\d\b", "[PHONE_REDACTED]", text)
    return text


def validate_no_remaining_pii(text: str) -> None:
    """Block external AI calls if email, phone number, or SBD-like pattern remains after stripping."""
    if re.search(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", text):
        raise ValueError("Phát hiện địa chỉ email còn sót trong văn bản. Vui lòng xóa thông tin cá nhân khỏi file trước khi gửi AI.")
    if re.search(r"\b0(?:\d[\s.\-]?){8,9}\d\b", text):
        raise ValueError("Phát hiện số điện thoại còn sót trong văn bản. Vui lòng xóa thông tin cá nhân khỏi file trước khi gửi AI.")
    if re.search(r"(?i)\b(?:SBD|Số\s*báo\s*danh)\s*[:：]?\s*[A-Z0-9_-]{3,}\b|\bHSG\d{2,}\b", text):
        raise ValueError("Phát hiện chuỗi giống SBD còn sót trong văn bản. Vui lòng xóa thông tin cá nhân khỏi file trước khi gửi AI.")


def normalize_pdf_text(text: str) -> str:
    """Clean PDF noise and unglue math variables concatenated to words during glyph extraction."""
    text = clean_pdf_noise(text)
    # Fix glued words common in Vietnamese CP exam PDFs
    text = re.sub(r"(dãy)\s*([a-zA-Z])\s*(gồm)\s*([nmkNMKhH])\s*(số)", r"\1 \2 \3 \4 \5", text)
    text = re.sub(r"([A-Za-zÀ-ỹ])(\()", r"\1 \2", text)
    text = re.sub(r"(\))([A-Za-zÀ-ỹ])", r"\1 \2", text)
    text = re.sub(r"(dãy)([a-zA-Z])\b", r"\1 \2", text)
    text = re.sub(r"(gồm)([nmkNMKhH])\s*(số)", r"\1 \2 \3", text)
    text = re.sub(r"(Chứa|chứa)([nmkNMKhH])\s*(số)", r"\1 \2 \3", text)
    text = re.sub(r"(dương)([a-zA-Z])\s*1\b", r"\1 \2 1", text)
    text = re.sub(r"(tổng)\s*([a-zA-Z])\s*([ijk])?", r"\1 \2 \3", text)
    text = re.sub(r"([a-zA-Z])(chia\b)", r"\1 \2", text)
    text = re.sub(r"([a-zA-Z0-9])(\+)", r"\1 \2", text)
    text = re.sub(r"(\+)([a-zA-Z0-9])", r"\1 \2", text)
    return text


VIETNAMESE_WORDS = {
    "An", "Em", "In", "Di", "Ba", "Ca", "Do", "Ra", "On", "No",
    "Am", "Ta", "To", "Bi", "Mi", "La", "Ha", "Le", "Ly", "My",
}


def format_latex_math(text: str) -> str:
    """Detect and format math symbols, powers of 10, variable subscripts, and inequalities with LaTeX KaTeX."""
    # 1. Translate Unicode math italic characters
    text = text.translate(MATH_TRANSLATIONS)

    # 2. Fix powers of 10 (e.g. 1012 -> 10^{12}, 1018 -> 10^{18}) without corrupting adjacent table numbers
    for p in POWERS_OF_10:
        # Match 10{p} directly attached, e.g. 1018, 1012, 106, 109, 105, 103 or with space after operator
        text = re.sub(rf"(?<=[≤≥=<>~≈\(\,\-\*\^])\s*10\s*{p}\b", rf"10^{{{p}}}", text)
        text = re.sub(rf"\b(quá|đến|tới|bằng|khoảng|với|từ)\s+10\s*{p}\b", rf"\1 10^{{{p}}}", text)
        text = re.sub(rf"\b10\^{p}\b", rf"10^{{{p}}}", text)
        text = re.sub(rf"\b10{p}\b(?=\s*(?:;\s*|,\s*|\.\s*|\)\s*|$))", rf"10^{{{p}}}", text)

    # 3. Standard symbol replacements
    text = text.replace("≤", r"\le ").replace("≥", r"\ge ").replace("≠", r"\ne ")
    text = text.replace("×", r"\times ").replace("→", r"\to ").replace("…", r"\dots ")
    text = re.sub(r"(?<!\$)\\to(?!\$)", r"$\\to$", text)

    # 4. Standard variable subscripts:
    # Repair common PDF extraction output for a sequence: "a 1, a 2, ..., a n".
    text = re.sub(
        r"(?i)\ba\s*1\s*,\s*a\s*2\s*,\s*(?:\\dots|\.\.\.)\s*,\s*a\s*n\b",
        r"$a_1, a_2, \\dots, a_n$",
        text,
    )
    # In mathematical lists, repair whitespace-separated subscripts: a 1, a 2, a 3.
    text = re.sub(
        r"(?i)\ba\s*([1-9]\d*)\s*,\s*a\s*([1-9]\d*)(?:\s*,\s*a\s*([1-9]\d*))+",
        lambda m: "$" + re.sub(r",\s*", ", ", re.sub(r"(?i)\ba\s*(\d+)", r"a_\1", m.group(0))) + "$",
        text,
    )

    # A1, A2, ..., AN -> $A_1, A_2, \dots, A_N$
    text = re.sub(
        r"\b([A-Za-z])1,\s*([A-Za-z])2,\s*(?:\\dots|\.\.\.),\s*([A-Za-z])([Nnmk])\b",
        r"$\1_1, \1_2, \\dots, \1_{\4}$",
        text,
    )
    # AL, AL+1, ..., AR -> $A_L, A_{L+1}, \dots, A_R$
    text = re.sub(
        r"\b([A-Za-z])L,\s*([A-Za-z])L\+1,\s*(?:\\dots|\.\.\.),\s*([A-Za-z])R\b",
        r"$\1_L, \1_{L+1}, \\dots, \1_R$",
        text,
    )

    # Variable subscripts: Only uppercase letter + index in (i, j, k) to avoid touching Vietnamese words like "An", "Em"
    def _subscript_replace(m):
        prefix = m.group(1)
        var = m.group(2)
        idx = m.group(3)
        word = f"{var}{idx}"
        if word in VIETNAMESE_WORDS:
            return f"{prefix}{word}"
        if idx in ("i", "j", "k"):
            return f"{prefix}${var}_{idx}$"
        return f"{prefix}{word}"

    text = re.sub(r"(?<=[,\s\(\-\+])([A-Z])([ijk])(?=[,\s\)\;\.\:]|$)", r"$\1_\2$", text)

    # Ta, Tb, Tc -> $T_a, T_b, T_c$
    text = re.sub(r"\bT([abcxyz])\b", r"$T_\1$", text)

    # 5. Fix square exponents e.g. "9 = 32" -> "9 = 3^2"
    text = re.sub(r"\b(\d+)\s*=\s*(\d+)2\b", r"$\1 = \2^2$", text)

    # 6. Wrap mathematical inequalities in $...$
    # A. Parenthesized: e.g. (1 \le n \le 10^5) or (a, b, c \le 10^{12})
    def _wrap_in_parens(m):
        inner = m.group(1).strip()
        if inner.startswith("$") and inner.endswith("$"):
            return f"({inner})"
        inner = inner.replace("$", "")
        return f"(${inner}$)"

    text = re.sub(r"\(([^\(\)\n]*?\\(?:le|ge|ne|times|to)\b[^\(\)\n]*)\)", _wrap_in_parens, text)

    # B. Unparenthesized: e.g. "1 \le L \le R \le 10^6" -> "$1 \le L \le R \le 10^6$"
    pattern_ineq = re.compile(
        r"(?<!\$)\b([0-9a-zA-Z_]\s*\\(?:le|ge)\s+[^\n;,\.\$]+(?:\s*\\(?:le|ge)\s+[^\n;,\.\$]+)*)(?=[\;\,\.\n]|$)"
    )

    def _wrap_raw_ineq(m):
        expr = m.group(1).strip()
        # Clean extra spaces
        expr = re.sub(r"\s+", " ", expr)
        return f"${expr}$"

    text = pattern_ineq.sub(_wrap_raw_ineq, text)

    # 7. Inline single variables with ranges: e.g. "Q = 1" -> "$Q = 1$"
    text = re.sub(r"(?<=\s)([A-Za-z])\s*=\s*(\d+)(?=[\s\;\,\.]|$)", r"$\1 = \2$", text)

    # 8. Highlight file names in code spans: e.g. TONGUOC.INP -> `TONGUOC.INP`
    text = re.sub(r"(?<!`)\b([A-Za-z0-9_-]+\.(?:inp|out|in|ans))\b(?!`)", r"`\1`", text, flags=re.I)

    # 9. Safety cleanup: never allow $A_n$, $E_m$, $I_n$ to slip through
    text = re.sub(r"\$A_n\$", "An", text)
    text = re.sub(r"\$E_m\$", "Em", text)
    text = re.sub(r"\$I_n\$", "In", text)

    return text


def format_subtasks_and_sections(text: str) -> str:
    """Format sections like Yêu cầu, Dữ liệu vào, Kết quả, Giới hạn/Subtask."""
    # Find boundary where requirements or input begins
    boundary_match = re.search(r"(?:^|\n)\s*(?:Yêu cầu|YÊU CẦU|Dữ liệu vào|Dữ liệu|DỮ LIỆU)\s*[:：]", text)
    boundary_pos = boundary_match.start() if boundary_match else len(text)

    # In problem narrative (before boundary): replace "Ví dụ:" with "*Ví dụ:*"
    narrative_part = text[:boundary_pos]
    rest_part = text[boundary_pos:]

    narrative_part = re.sub(
        r"(?:^|\n)\s*(Ví dụ|VÍ DỤ)\s*[:：]\s*",
        r"\n*Ví dụ:* ",
        narrative_part,
    )

    text = narrative_part + rest_part

    # Headings
    text = re.sub(r"(?:^|\n)\s*(Yêu cầu|YÊU CẦU)\s*[:：]\s*", r"\n\n#### Yêu cầu\n", text)
    text = re.sub(r"(?:^|\n)\s*(Dữ liệu vào|Dữ liệu|DỮ LIỆU VÀO|DỮ LIỆU)\s*[:：]\s*", r"\n\n#### Dữ liệu vào\n", text)
    text = re.sub(r"(?:^|\n)\s*(Kết quả ra|Kết quả|KẾT QUẢ RA|KẾT QUẢ)\s*[:：]\s*", r"\n\n#### Kết quả\n", text)
    text = re.sub(r"(?:^|\n)\s*(Ví dụ|VÍ DỤ|Ví dụ mẫu)\s*[:：]\s*", r"\n\n#### Ví dụ\n", text)
    text = re.sub(r"(?:^|\n)\s*(Giới hạn|Ràng buộc|GIỚI HẠN|RÀNG BUỘC)\s*[:：]\s*", r"\n\n#### Giới hạn\n", text)

    # Subtask bullet points
    # e.g. " Subtask 1: có 70% test..." or "● Có 40% số điểm..."
    text = re.sub(
        r"(?:^|\n)\s*[●•\-\*]\s*(Subtask\s*\d+|Có\s*\d+%\s*số\s*điểm|Có\s*\d+%\s*test|Ràng\s*buộc\s*\d+)\s*[:：]\s*",
        r"\n- **\1:** ",
        text,
        flags=re.I,
    )
    # Generic bullet points
    text = re.sub(r"(?:^|\n)\s*[●•]\s*", r"\n- ", text)

    return text


def format_sample_table(text: str, io_base: str = "") -> str:
    """Detect example blocks and convert into clean Markdown tables."""
    pattern = re.compile(r"(#### Ví dụ\s*\n)(.*?)(?=\n####|\n###|\Z)", re.S)
    m = pattern.search(text)
    if not m:
        return text

    header = m.group(1)
    body = m.group(2).strip()

    # If the text already has a markdown table, keep it
    if "| --- |" in body or "| :-" in body or "|-|" in body:
        return text

    lines = [l.strip() for l in body.split("\n") if l.strip()]
    if not lines:
        return text

    first_line = lines[0]
    clean_first = first_line.replace("`", "")
    m_cols = re.search(
        r"([A-Za-z0-9_-]+\.(?:INP|in|inp))\s+([A-Za-z0-9_-]+\.(?:OUT|out|ans))(?:\s+(GIẢI THÍCH|Ghi chú))?",
        clean_first,
        re.I,
    )

    if m_cols:
        inp_col = f"`{m_cols.group(1).upper()}`"
        out_col = f"`{m_cols.group(2).upper()}`"
        has_exp = bool(m_cols.group(3))

        table_lines = []
        if has_exp:
            table_lines.append(f"|{inp_col}|{out_col}|GIẢI THÍCH|")
            table_lines.append("|-|-|-|")
        else:
            table_lines.append(f"|{inp_col}|{out_col}|")
            table_lines.append("|-|-|")

        data_lines = lines[1:]
        rows = []
        for d in data_lines:
            # Skip noise lines inside table
            if re.search(r"^(?:ĐỀ\s*(?:THI\s*)?CHÍNH\s*THỨC|Trang\s*\d+|[-–—]{2,})", d, re.I):
                continue

            parts = d.split()
            if not parts:
                continue

            exp_idx = -1
            for i, p in enumerate(parts):
                if re.search(
                    r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]",
                    p,
                    re.I,
                ) or (i >= 2 and p in ["Tổng", "Xâu", "Số", "Vì", "Do", "Có", "Giải", "→"]):
                    exp_idx = i
                    break

            if exp_idx != -1 and exp_idx >= 2:
                inp_val = " ".join(parts[: exp_idx - 1])
                out_val = parts[exp_idx - 1]
                exp_val = " ".join(parts[exp_idx:])
                rows.append((inp_val, out_val, exp_val))
            elif len(parts) >= 2:
                inp_val = " ".join(parts[:-1])
                out_val = parts[-1]
                rows.append((inp_val, out_val, ""))
            elif len(parts) == 1:
                # If only one token, check if previous row needs explanation or row addition
                if rows and has_exp:
                    # append to previous explanation
                    rows[-1] = (rows[-1][0], rows[-1][1], f"{rows[-1][2]} {parts[0]}")
                else:
                    rows.append((parts[0], "", ""))

        for inp_val, out_val, exp_val in rows:
            if has_exp:
                table_lines.append(f"|{inp_val}|{out_val}|{exp_val}|")
            else:
                table_lines.append(f"|{inp_val}|{out_val}|")

        table_str = "\n".join(table_lines)
        return text[: m.start()] + f"{header}{table_str}\n" + text[m.end() :]

    return text


def extract_contest_overview(full_text: str) -> Dict[str, Dict]:
    """Parse the 'TỔNG QUAN BÀI THI' table to get exact problem titles, codes, files, and scores."""
    overview_map = {}
    ov_match = re.search(
        r"TỔNG QUAN\s*(?:BÀI|ĐỀ)\s*THI.*?(?=(?:Bài|Câu|BÀI|CÂU|Problem|Task)\s*1\b)",
        full_text,
        flags=re.S | re.I,
    )
    if not ov_match:
        return overview_map

    ov_text = ov_match.group(0)
    # Match lines like:
    # 1 Tổng ước TONGUOC.* TONGUOC.INP TONGUOC.OUT 6,0
    # 1 Bàn học sinh CAU1.* CAU1.INP CAU1.OUT 2,5
    # SỐ CHÍNH PHƯƠNG CHINHPHUONG.* CHINHPHUONG.INP CHINHPHUONG.OUT 1024MB 1 giây
    lines = ov_text.split("\n")
    for line in lines:
        # Check if line contains .INP or .OUT
        m = re.search(
            r"(?:^|\s*)(\d+)?\s*([A-Za-zÀ-ỹ0-9\s]{2,30}?)\s+([A-Za-z0-9_-]+)\.\*\s+([A-Za-z0-9_-]+\.INP)\s+([A-Za-z0-9_-]+\.OUT)(?:\s+(\d+[,\.]\d+|\d+))?",
            line,
            flags=re.I,
        )
        if m:
            idx = m.group(1) or ""
            title = m.group(2).strip()
            code = m.group(3).strip().upper()
            inp = m.group(4).strip()
            out = m.group(5).strip()
            pts = m.group(6) or ""
            if pts:
                pts = pts.replace(",", ".")

            overview_map[code] = {
                "index": idx,
                "title": title,
                "code": code,
                "io_filename": code.upper(),
                "inp_file": inp,
                "out_file": out,
                "points": float(pts) if pts else 100.0,
            }
            if idx:
                overview_map[f"NUM_{idx}"] = overview_map[code]

    return overview_map


def normalize_io_slug(val: Optional[str], default_code: str = "") -> str:
    s = str(val or default_code).strip()
    s = re.sub(r"\.(?:inp|out|in)$", "", s, flags=re.I).strip()
    s = re.sub(r"[^A-Za-z0-9_-]", "", s)
    return s.upper() if s else default_code.upper().strip()


def _strip_accents_pascal(text: str) -> str:
    import unicodedata
    s = (text or "").replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    words = re.findall(r"[A-Za-z0-9]+", s)
    return "".join(w[:1].upper() + w[1:] for w in words) or "ToanQuoc"


def format_exam_title_and_code(
    category: str,
    year: int,
    organizer: str,
    school_year: Optional[str] = None,
) -> tuple[str, str]:
    """Format exam title as '<Round> | <SchoolYear> | Tỉnh / Thành phố <Province>' and slug as '<PREFIX>-<Province>-<YY1YY2>'."""
    round_map = {
        "Tuyển sinh 10 Chuyên": ("TS10", "TS10"),
        "HSG THCS": ("HSG THCS", "HSGT"),
        "HSG THPT": ("HSG THPT", "HSGT"),
        "HSG Quốc gia": ("HSG Quốc gia", "HSGQG"),
        "Chọn Đội tuyển": ("Chọn ĐT", "DTQG"),
        "Đề luyện Đội tuyển": ("Đề luyện Đội tuyển", "DLDT"),
        "Olympic 30/4": ("Olympic 30/4", "OLY304"),
        "Tin học trẻ": ("Tin học trẻ", "THT"),
        "Duyên hải Bắc Bộ": ("Duyên hải Bắc Bộ", "DHBB"),
        "Trại hè Hùng Vương": ("Trại hè Hùng Vương", "THHV"),
    }
    round_label, prefix = round_map.get(category, (category or "HSG", "EXAM"))

    sy = (school_year or "").strip()
    m_sy = re.search(r"(20\d\d)\s*[-–/]\s*(20\d\d)", sy)
    if m_sy:
        y1, y2 = int(m_sy.group(1)), int(m_sy.group(2))
        sy_display = f"{y1} - {y2}"
        yr_slug = f"{str(y1)[-2:]}{str(y2)[-2:]}"
    else:
        y2 = int(year or 2026)
        y1 = y2 - 1
        sy_display = f"{y1} - {y2}"
        yr_slug = f"{str(y1)[-2:]}{str(y2)[-2:]}"

    org_clean = (organizer or "Toàn quốc").strip()
    prov = re.sub(r"^(?:Tỉnh|Thành phố|TP\.?)\s*", "", org_clean, flags=re.I).strip()
    if prov in ("Toàn quốc", "Không xác định", ""):
        org_display = prov or "Toàn quốc"
        org_slug = _strip_accents_pascal(org_display)
    elif org_clean.lower().startswith("trường"):
        org_display = org_clean
        org_slug = _strip_accents_pascal(re.sub(r"^trường\s*(?:thcs|thpt)?\s*", "", org_clean, flags=re.I))
    else:
        org_display = f"Tỉnh / Thành phố {prov}"
        org_slug = _strip_accents_pascal(prov)

    title = f"{round_label} | {sy_display} | {org_display}"
    code = f"{prefix}-{org_slug}-{yr_slug}"
    return title, code


def extract_exam_info_heuristic(full_text: str) -> Dict:
    """Extract contest title, category (đợt thi: HSG, TS10, etc.), year (năm thi), and organizer from contest text."""
    header = full_text[:2500]
    header_lower = header.lower()

    # 1. Year (năm thi) & school year
    year = 2025
    school_year = None
    m_year = re.search(r"(20\d\d)\s*[-–/]\s*(20\d\d)", header)
    if m_year:
        y1, y2 = int(m_year.group(1)), int(m_year.group(2))
        school_year = f"{y1} - {y2}"
        # Với năm học Y1 - Y2 (VD: 2024 - 2025), kỳ thi diễn ra vào năm kết thúc Y2 (2025)
        if y2 - y1 == 1 and y2 <= 2035:
            year = y2
        else:
            year = y1
    else:
        m_single = re.search(r"năm\s*(?:học\s*)?(20\d\d)", header, re.I)
        if m_single:
            year = int(m_single.group(1))
        else:
            m_any = re.search(r"\b(202[0-9]|201[5-9])\b", header)
            if m_any:
                year = int(m_any.group(1))

    # 2. Category / Đợt thi (HSG, TS10, etc.)
    cat = "HSG THPT"
    if any(k in header_lower for k in ["tuyển sinh 10", "vào lớp 10", "chuyên hạ long", "lớp 10 thpt chuyên", "ts10", "tuyển sinh lớp 10"]):
        cat = "Tuyển sinh 10 Chuyên"
    elif any(k in header_lower for k in ["lớp 9", "lớp 8", "thcs"]):
        cat = "HSG THCS"
    elif any(k in header_lower for k in ["chọn đội tuyển", "đội tuyển hsg", "vòng 2", "đtqg"]):
        cat = "Chọn Đội tuyển"
    elif any(k in header_lower for k in ["luyện đội tuyển", "đề luyện đội tuyển", "đề luyện tập", "luyện tập đội tuyển", "tập huấn"]):
        cat = "Đề luyện Đội tuyển"
    elif any(k in header_lower for k in ["quốc gia", "hsgqg"]):
        cat = "HSG Quốc gia"
    elif any(k in header_lower for k in ["duyên hải", "dhbb"]):
        cat = "Duyên hải Bắc Bộ"
    elif any(k in header_lower for k in ["hùng vương", "thhv"]):
        cat = "Trại hè Hùng Vương"
    elif any(k in header_lower for k in ["30/4", "30 tháng 4"]):
        cat = "Olympic 30/4"
    elif any(k in header_lower for k in ["tin học trẻ"]):
        cat = "Tin học trẻ"
    elif any(k in header_lower for k in ["học sinh giỏi", "hsg", "thpt", "lớp 12", "lớp 11", "lớp 10"]):
        cat = "HSG THPT"

    # 3. Province / Organizer
    org = "Toàn quốc"
    try:
        from .constants import VIETNAM_PROVINCES_63
    except ImportError:
        try:
            from app.constants import VIETNAM_PROVINCES_63
        except ImportError:
            VIETNAM_PROVINCES_63 = ["Bắc Ninh", "Hải Phòng", "Quảng Ninh", "Hà Nội", "Đà Nẵng", "Huế", "Cần Thơ", "Hồ Chí Minh"]

    for p in VIETNAM_PROVINCES_63:
        if p.lower() in header_lower:
            org = p
            break

    # 4. Form title & slug
    title, code = format_exam_title_and_code(cat, year, org, school_year=school_year)

    return {
        "code": code,
        "title": title,
        "category": cat,
        "year": year,
        "school_year": school_year or f"{year - 1} - {year}",
        "organizer": org,
        "scope": org,
    }


def split_problems_heuristic(full_text: str) -> List[Dict]:
    """Split the PDF full text into distinct problems and format each with Markdown + LaTeX."""
    overview = extract_contest_overview(full_text)

    # Find problem start positions: "Bài 1", "Câu 1", "Problem 1", "BÀI 1", "Task 1"
    heading_regex = re.compile(
        r"(?:^|\n)\s*((?:Bài|Câu|BÀI|CÂU|Problem|Task)\s*(\d+)(?:\s*\([^)]*\))?\s*[\.:\)]\s*([^\n]+))",
        re.I,
    )
    matches = list(heading_regex.finditer(full_text))

    if not matches:
        # Fallback: single problem
        return [{
            "code": "DE_THI",
            "title": "Đề thi",
            "io_filename": "",
            "markdown": format_subtasks_and_sections(format_latex_math(clean_pdf_noise(full_text))),
        }]

    problems = []
    for i, m in enumerate(matches):
        raw_heading = m.group(1).strip()
        num_str = m.group(2)
        inline_title = m.group(3).strip()

        start_pos = m.start()
        end_pos = matches[i + 1].start() if i + 1 < len(matches) else len(full_text)
        prob_raw = full_text[start_pos:end_pos].strip()

        # Clean noise
        cleaned = clean_pdf_noise(prob_raw)

        # Lookup in overview table
        info = overview.get(f"NUM_{num_str}", {})

        # Determine problem code
        code = info.get("code")
        if not code:
            # Check for file names like TONGUOC.INP in the problem text
            io_match = re.search(r"\b([A-Za-z0-9_-]+)\.(?:inp|in)\b", cleaned, re.I)
            if io_match:
                code = io_match.group(1).upper()
            else:
                code = f"BAI{num_str}"

        # Determine problem title
        title = info.get("title") or inline_title
        # Remove score notations from title if present
        title = re.sub(r"\s*\(\s*(?:\d+[,\.]\d+|\d+)\s*(?:điểm|đ)\s*\)\s*", " ", title, flags=re.I)
        title = re.sub(r"\s+([.:])", r"\1", title)
        title = re.sub(r"\s*-\s*", " - ", title)
        title = re.sub(r"\s{2,}", " ", title)
        title = re.sub(r"^((?:Bài|Câu|BÀI|CÂU|Problem|Task)\s*\d+)\s+([A-Za-zÀ-ỹ0-9])", r"\1: \2", title).strip()

        # Format markdown + LaTeX
        formatted = format_latex_math(cleaned)
        formatted = format_subtasks_and_sections(formatted)

        io_name = normalize_io_slug(info.get("io_filename"), code)
        formatted = format_sample_table(formatted, io_name)

        # Determine heuristic difficulty & category
        diff = "easy" if i == 0 else ("medium" if i < 3 else "hard")
        cat = "Chưa phân loại"
        lower_text = cleaned.lower()
        if any(k in lower_text for k in ["đồ thị", "cây", "đỉnh", "cạnh", "dijkstra", "bfs", "dfs"]):
            cat = "Đồ thị"
        elif any(k in lower_text for k in ["quy hoạch động", "dãy con", "bảng phương án"]):
            cat = "Quy hoạch động"
        elif any(k in lower_text for k in ["ước", "nguyên tố", "chia hết", "ước chung", "bội chung", "mod", "modulo"]):
            cat = "Toán học"
        elif any(k in lower_text for k in ["xâu", "kí tự", "ký tự", "chuỗi"]):
            cat = "Mảng & Chuỗi"

        # Ensure top heading is clean and has no score notations
        # e.g. "### Bài 1. Tổng ước" or "### Bài 1: Tổng ước"
        clean_raw_heading = re.sub(r"\s*\(\s*(?:\d+[,\.]\d+|\d+)\s*(?:điểm|đ)\s*\)\s*", " ", raw_heading, flags=re.I)
        clean_raw_heading = re.sub(r"\s+([.:])", r"\1", clean_raw_heading)
        clean_raw_heading = re.sub(r"\s*-\s*", " - ", clean_raw_heading)
        clean_raw_heading = re.sub(r"\s{2,}", " ", clean_raw_heading)
        clean_raw_heading = re.sub(r"^((?:Bài|Câu|BÀI|CÂU|Problem|Task)\s*\d+)\s+([A-Za-zÀ-ỹ0-9])", r"\1: \2", clean_raw_heading).strip()
        formatted = re.sub(
            r"^(?:Bài|Câu|BÀI|CÂU|Problem|Task)\s*\d+[^:\n\.]*[\.:\)]\s*[^\n]+",
            f"### {clean_raw_heading}",
            formatted,
            count=1,
            flags=re.I,
        )

        problems.append({
            "code": code,
            "title": title,
            "io_filename": io_name,
            "difficulty": diff,
            "category": cat,
            "points": info.get("points", 100.0),
            "markdown": formatted,
        })

    return problems


def sanitize_markdown_output(md: str, io_filename: str = "") -> str:
    """Post-process markdown from Groq or the heuristic parser to follow CP standards."""
    if not md:
        return ""

    # 0. Unescape literal escaped newlines and tabs from JSON/LLM output
    iter_unescape = 0
    while "\\n" in md and iter_unescape < 5:
        md = md.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t")
        iter_unescape += 1

    # 0b. Protect HTML <br> tags from being mangled into <$br>1$ or <br >
    md = re.sub(r"<br\s*/?>", "___HTML_BR___", md, flags=re.I)

    # 1. Clean noise
    md = clean_pdf_noise(md)

    # 2. Normalize Unicode math symbols emitted by LLM or PDF
    md = md.translate(MATH_TRANSLATIONS)
    md = md.replace("≤", r"\le ").replace("≥", r"\ge ").replace("≠", r"\ne ").replace("×", r"\times ").replace("…", r"\dots ")

    # 3. Resolve target I/O filename
    target_io = (io_filename or "").strip().upper()
    if not target_io:
        m_slug = re.search(r"\b([A-Za-z0-9_-]+)\.(?:INP|inp)\b", md)
        if m_slug:
            target_io = m_slug.group(1).upper()

    # 4. Clean any leftover placeholder <TÊN_BÀI>.INP, `[MÃ_BÀI]`.INP, `<TÊN_BÀI>`.INP etc.
    if target_io:
        md = re.sub(
            r"[`<\[]+\s*(?:TÊN\s*BÀI|TEN\s*BAI|TÊN_BÀI|TEN_BAI|TÊN_FILE|TEN_FILE|MÃ_BÀI|MA_BAI|BÀI|BAI|NAME|PROBLEM_CODE|MÃ_FILE|TEN_INPUT|TEN_OUTPUT)\s*[`>\]]*\s*\.\s*(INP|inp)`?",
            f"`{target_io}.INP`",
            md,
            flags=re.I,
        )
        md = re.sub(
            r"[`<\[]+\s*(?:TÊN\s*BÀI|TEN\s*BAI|TÊN_BÀI|TEN_BAI|TÊN_FILE|TEN_FILE|MÃ_BÀI|MA_BAI|BÀI|BAI|NAME|PROBLEM_CODE|MÃ_FILE|TEN_INPUT|TEN_OUTPUT)\s*[`>\]]*\s*\.\s*(OUT|out|ans)`?",
            f"`{target_io}.OUT`",
            md,
            flags=re.I,
        )
        md = re.sub(r"<\s*(?:TÊN\s*BÀI|TEN\s*BAI|TÊN_BÀI|TEN_BAI|TÊN_FILE|TEN_FILE|MÃ_BÀI|MA_BAI)\s*>", target_io, md, flags=re.I)

    # 5. Capitalize all I/O filenames and wrap in backticks throughout the markdown
    # e.g. `CAPSO`.INP -> `CAPSO.INP`, capso.inp -> `CAPSO.INP`, TRANH.OUT -> `TRANH.OUT`
    md = re.sub(r"`([A-Za-z0-9_-]+)`\.(INP|OUT|inp|out|ans)`?", lambda m: f"`{m.group(1).upper()}.{m.group(2).upper()}`", md, flags=re.I)
    md = re.sub(r"`([A-Za-z0-9_-]+)\.(INP|OUT|inp|out|ans)`", lambda m: f"`{m.group(1).upper()}.{m.group(2).upper()}`", md, flags=re.I)
    md = re.sub(r"(?<!`)\b([A-Za-z0-9_-]+)\.(INP|OUT|inp|out)\b(?!`)", lambda m: f"`{m.group(1).upper()}.{m.group(2).upper()}`", md, flags=re.I)

    # 5b. Strip score notation and standardize H3 title line
    lines = md.splitlines()
    if lines:
        first_line = lines[0].strip()
        m_h = re.match(
            r"^(?:###\s*)?(?:Bài|Câu|BÀI|CÂU|Problem|Task)\s*0?(\d+)[^:\n\.]*[\.:\)]\s*([^\n]+)",
            first_line,
            re.I,
        )
        if m_h:
            num = m_h.group(1)
            name = m_h.group(2).strip()
            name = re.sub(r"\s*\(\s*(?:\d+[,\.]\d+|\d+)\s*(?:điểm|đ)\s*\)\s*", " ", name, flags=re.I)
            name = re.sub(r"\s+([.:])", r"\1", name).strip()
            name = re.sub(r"^[-–—:\.]\s*", "", name).strip()
            lines[0] = f"### Bài {num}: {name}"
        elif not first_line.startswith("###") and first_line:
            lines[0] = f"### {first_line}"

        def _clean_heading(l):
            if not l.startswith("###"):
                return l
            s = re.sub(r"\s*\(\s*(?:\d+[,\.]\d+|\d+)\s*(?:điểm|đ)\s*\)\s*", " ", l, flags=re.I)
            s = re.sub(r"\s+([.:])", r"\1", s)
            s = re.sub(r"\s*-\s*", " - ", s)
            s = re.sub(r"\s{2,}", " ", s)
            s = re.sub(r"^(###\s*(?:Bài|Câu|BÀI|CÂU|Problem|Task)\s*\d+)\s+([A-Za-zÀ-ỹ0-9])", r"\1: \2", s)
            return s.strip()

        lines = [_clean_heading(l) for l in lines]
        md = "\n".join(lines)

    # 6. Standardize H4 headings: Yêu cầu, Dữ liệu vào, Kết quả, Ví dụ, Giới hạn
    md = re.sub(r"(?m)^\s*(?:#{2,4}\s*|\*\*)?(Yêu cầu|YÊU CẦU)(?:\*\*)?(?:\s*[:：]|\s*$)", r"\n\n#### Yêu cầu\n", md)
    md = re.sub(r"(?m)^\s*(?:#{2,4}\s*|\*\*)?(Dữ liệu vào|Dữ liệu|DỮ LIỆU VÀO|DỮ LIỆU)(?:\*\*)?(?:\s*[:：]|\s*$)", r"\n\n#### Dữ liệu vào\n", md)
    md = re.sub(r"(?m)^\s*(?:#{2,4}\s*|\*\*)?(Kết quả ra|Kết quả|KẾT QUẢ RA|KẾT QUẢ)(?:\*\*)?(?:\s*[:：]|\s*$)", r"\n\n#### Kết quả\n", md)
    md = re.sub(r"(?m)^\s*(?:#{2,4}\s*|\*\*)?(Ví dụ|VÍ DỤ)(?:\*\*)?(?:\s*[:：]|\s*$)", r"\n\n#### Ví dụ\n", md)
    md = re.sub(r"(?m)^\s*(?:#{2,4}\s*|\*\*)?(Giới hạn|Ràng buộc|GIỚI HẠN|RÀNG BUỘC|Subtasks?|SUBTASKS?)(?:\*\*)?(?:\s*[:：]|\s*$)", r"\n\n#### Giới hạn\n", md)

    # Remove duplicate "Ví dụ:" right below "#### Ví dụ"
    md = re.sub(r"(####\s*Ví dụ\s*\n+)(?:(?:Ví dụ|VÍ DỤ)\s*[:：]?\s*\n+)+", r"\1", md, flags=re.I)

    if "#### Dữ liệu vào" not in md:
        md = re.sub(r"(?m)^(Đọc từ file\s+[`A-Za-z0-9_.-]+)", r"\n#### Dữ liệu vào\n\1", md)

    # 7. Split bullet points that got merged onto one line: e.g. "Dòng 1: ... • Dòng 2: ..."
    md = re.sub(r"([.;])\s*[•*+-]\s*(Dòng\s+\d+|Test\s+\d+|Subtask\s+\d+|Thẻ\s+\d+)", r"\1\n- \2", md)
    md = re.sub(r"(?<=\))\s*[•*+-]\s*(Dòng\s+\d+|Test\s+\d+|Subtask\s+\d+|Thẻ\s+\d+)", r"\n- \1", md)
    md = re.sub(r"(?m)^\s*[•*+]\s+", "- ", md)

    # 8. Common spaced subscripts: a1, a2, ..., an -> $a_1, a_2, \dots, a_n$ or a1, ..., an -> $a_1, \dots, a_n$
    sequence_pattern = re.compile(
        r"(?i)(?P<lead>[\s\(]*)\$?\s*([a-zA-Z])_?\s*1\s*\$?\s*(?:,\s*\$?\s*(?:\2)_?\s*2\s*\$?)?\s*,\s*(?:\\dots|…|(?:\.\s*){3,})\s*,\s*\$?\s*(?:\2)_?\s*([nmkNMKL-Z])\s*\$?(?P<trail>[\s\)\.\,]*)"
    )
    def _replace_seq(m):
        lead = m.group("lead")
        var = m.group(2).lower()
        idx = m.group(3).lower()
        trail = m.group("trail")
        has_two = bool(re.search(r"_?\s*2", m.group(0)))
        if has_two:
            body = f"{var}_1, {var}_2, \\dots, {var}_{idx}"
        else:
            body = f"{var}_1, \\dots, {var}_{idx}"
        if trail.startswith("("):
            trail = " " + trail
        return f"{lead}${body}${trail}"
    md = sequence_pattern.sub(_replace_seq, md)

    # 9. Variable arithmetic: ai + aj -> $a_i + a_j$, a_i + a_j -> $a_i + a_j$
    md = re.sub(r"\b([a-z])([ijk])\s*([+\-*/])\s*([a-z])([ijk])\b", r"$\1_\2 \3 \4_\5$", md)
    md = re.sub(r"\b([a-z]_[a-z0-9]+)\s*([+\-*/])\s*([a-z]_[a-z0-9]+)\b", r"$\1 \2 \3$", md)

    # 10. In math context, ai, aj, ak -> a_i, a_j, a_k
    md = re.sub(r"(?<=\b)(a|b|c|x|y)([ijk])(?=\s*(?:<=|>=|<|>|=|\\le|\\ge|\+|-|\*|\/|\)))", r"\1_\2", md)
    md = re.sub(r"(?<=[(,\s])(a|b|c|x|y)([ijk])(?=\s*<=|\s*<|\s*=)", r"\1_\2", md)

    # 11. Expressions inside parentheses: (1 <= i < j <= n), (1 <= ai <= 10^6; 1 <= k <= 10^9), (|ai| <= 10^9)
    def _wrap_paren_math(m):
        inner = m.group(1).strip()
        if any(op in inner for op in ["<=", ">=", "\\le", "\\ge", "=", "<", ">", "\\times", "×", "*", "|", "10^"]):
            clauses = []
            for c in inner.split(";"):
                trimmed = c.strip()
                if not trimmed:
                    continue
                s = trimmed.replace("<=", r"\le ").replace(">=", r"\ge ").replace("×", r"\times ").replace("*", r"\times ")
                s = re.sub(r"10\^(\d+)", r"10^{\1}", s)
                s = re.sub(r"\b([a-zA-Z])([ijk])\b", r"\1_\2", s)
                s = re.sub(r"\$+", "", s)
                clauses.append(f"${s.strip()}$")
            return "(" + "; ".join(clauses) + ")"
        return m.group(0)

    md = re.sub(r"\(([a-zA-Z0-9_\^\{\}\s,\\\+\-\*\/<>=;|\.×–-]+)\)", _wrap_paren_math, md)

    # 12. Inequality chains outside parentheses (ignoring html <br>):
    # e.g. 1 < n <= 10^6, 10^3 < n <= 10^6
    term = r"(?:10\^\{\d+\}|10\^\d+|\d+|[a-zA-Z]_[a-zA-Z0-9]+|(?!(?:br|span|div)\b)[a-zA-Z]+)"
    op = r"(?:<=|>=|(?<!<)<(?!br)|(?<!>)>(?!br)|\\le|\\ge)"
    chain_p = re.compile(rf"(?<!\$)\b({term}\s*{op}\s*{term}(?:\s*{op}\s*{term})*)\b(?!\$)")
    def _wrap_chain(m):
        prefix = m.string[: m.start()]
        if prefix.count("$") % 2 == 1:
            return m.group(0)
        s = m.group(1).replace("<=", r"\le ").replace(">=", r"\ge ")
        s = re.sub(r"10\^(\d+)", r"10^{\1}", s)
        return f"${s}$"
    md = chain_p.sub(_wrap_chain, md)

    # 13. Fix whitespace-separated variable subscripts from PDF OCR: a i -> a_i, a j -> a_j, w i -> w_i, a i,j -> a_{i,j}
    md = re.sub(r"(?<!\$)\ba\s+([ijk])\b(?!\$)", r"a_\1", md)
    md = re.sub(r"(?<!\$)\bw\s+([ijk])\b(?!\$)", r"w_\1", md)
    md = re.sub(r"(?<!\$)\ba\s+i\s*,\s*j\b(?!\$)", r"a_{i,j}", md)

    # 14. Dimensions with \times: e.g. m\times n -> $m \times n$, k\times k -> $k \times k$
    md = re.sub(
        r"(?<!\$)\b([a-zA-Z0-9]+)\s*\\times\s*([a-zA-Z0-9]+)\b(?!\$)",
        lambda m: f"${m.group(1)} \\times {m.group(2)}$",
        md,
    )

    # 15. Isolated single equality: e.g. K = 2, K = 3
    md = re.sub(r"(?<!\$)\b([A-Z])\s*=\s*(\d+)\b(?!\$)", r"$\1 = \2$", md)

    # 16. Chains with commas like 1\le m, n\le 100 or 1 \le r, a, b \le 10^3
    def _wrap_comma_chain(m):
        prefix = m.string[: m.start()]
        if prefix.count("$") % 2 == 1:
            return m.group(0)
        s = m.group(0).strip().replace("<=", r"\le ").replace(">=", r"\ge ")
        s = re.sub(r"10\^(\d+)", r"10^{\1}", s)
        return f"${s}$"

    pattern_comma_chain = re.compile(
        r"(?<!\$)\b(\d+|[a-zA-Z]_[a-zA-Z0-9]+|[a-zA-Z])\s*(?:\\le|\\ge|<|>|<=|>=)\s*([a-zA-Z](?:\s*,\s*[a-zA-Z])+)\s*(?:\\le|\\ge|<|>|<=|>=)\s*(\d+(?:\^\{?\d+\}?)?|[a-zA-Z])(?!\$)"
    )
    md = pattern_comma_chain.sub(_wrap_comma_chain, md)

    # 16b. Mathematical inequalities in bullet lists under Giới hạn:
    # e.g. - 1 \le r, a, b \le 10^3. or - r, a, b \le 10^3 or - n \le 10^6
    def _wrap_bullet_constraint(m):
        prefix = m.group(1)
        expr = m.group(2).strip()
        suffix = m.group(3)
        expr = expr.replace("<=", r"\le ").replace(">=", r"\ge ")
        expr = re.sub(r"10\^(\d+)", r"10^{\1}", expr)
        return f"{prefix}${expr}${suffix}"

    md = re.sub(
        r"(?m)^(\s*-\s+)(?!\$)([a-zA-Z0-9_,\s\^\{\}\\\+\-\*\/<>=]+(?:\\le|\\ge|<=|>=|<|>)[a-zA-Z0-9_,\s\^\{\}\\\+\-\*\/<>=]+)([\.;]?\s*)$",
        _wrap_bullet_constraint,
        md,
    )

    # 17. Single variables in common Vietnamese CP phrases
    md = re.sub(r"(?i)\bchứa\s+(số\s+nguyên\s+dương\s+)?n\b", r"chứa \1$n$", md)
    md = re.sub(r"(?i)\bchứa\s+n\s+số\b", r"chứa $n$ số", md)
    md = re.sub(r"(?i)\bgồm\s+n\s+số\b", r"gồm $n$ số", md)
    md = re.sub(r"(?i)\bdãy\s+a\b", r"dãy $a$", md)
    md = re.sub(r"(?i)\btrong\s+dãy\s+a\b", r"trong dãy $a$", md)
    md = re.sub(r"(?i)\bcủa\s+dãy\s+a\b", r"của dãy $a$", md)
    md = re.sub(r"\bchỉ\s+số\s+\(i,\s*j\)", r"chỉ số $(i, j)$", md)

    # 18. Fix powers of 10 without curly braces: 10^6 -> 10^{6}
    md = re.sub(r"10\^(\d+)", r"10^{\1}", md)

    # 19. Convert <= and >= to \le and \ge inside math mode
    md = re.sub(r"(\$[^$\n]*?)(?:<=)(\s*[^$\n]*?\$)", r"\1\\le \2", md)
    md = re.sub(r"(\$[^$\n]*?)(?:>=)(\s*[^$\n]*?\$)", r"\1\\ge \2", md)

    # 20. Fix literal \n inside markdown table cells
    table_lines = []
    for line in md.split("\n"):
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            line = re.sub(r"(?<!\\)\\n", "<br>", line)
            line = line.replace(r"\n", "<br>")
        table_lines.append(line)
    md = "\n".join(table_lines)

    # 21. Format sample table if needed
    md = format_sample_table(md, io_filename)

    # 22. Clean double dollars inside single lines
    lines = []
    for line in md.split("\n"):
        if not line.strip().startswith("$$") and not line.strip().endswith("$$"):
            line = re.sub(r"\${2,}", "$", line)
        lines.append(line)
    md = "\n".join(lines)

    # 23. Fix accidental split words like 'c hia' -> 'chia'
    md = re.sub(r"\bc\s+hia\b", "chia", md)

    # 24. Safety cleanup: never allow $A_n$, $E_m$, $I_n$ (Vietnamese names/words).
    md = re.sub(r"\$A_n\$", "An", md)
    md = re.sub(r"\$E_m\$", "Em", md)
    md = re.sub(r"\$I_n\$", "In", md)

    # Ensure space between math closing and parenthesis opening: $a_n$($ -> $a_n$ ($
    md = re.sub(r"\$([a-zA-Z0-9_\^\{\}]+)\$\(", r"$\1$ (", md)
    md = re.sub(r"\n{3,}", "\n\n", md)

    # 25. Restore protected HTML <br> tags
    md = md.replace("___HTML_BR___", "<br>")

    return md.strip()


def extract_text_from_docx(docx_path: str) -> str:
    """Extract clean text and markdown tables from a DOCX file preserving document order."""
    text_parts = []
    try:
        import docx
        from docx.oxml.text.paragraph import CT_P
        from docx.oxml.table import CT_Tbl
        from docx.text.paragraph import Paragraph
        from docx.table import Table

        doc = docx.Document(docx_path)
        for child in doc.element.body:
            if isinstance(child, CT_P):
                p = Paragraph(child, doc)
                txt = p.text.strip()
                if txt:
                    text_parts.append(txt)
            elif isinstance(child, CT_Tbl):
                tbl = Table(child, doc)
                if not tbl.rows:
                    continue
                md_rows = []
                for r_idx, row in enumerate(tbl.rows):
                    row_cells = []
                    for cell in row.cells:
                        cell_txt = ' <br> '.join(line.strip() for line in cell.text.splitlines() if line.strip())
                        cell_txt = cell_txt.replace('|', r'\|')
                        row_cells.append(cell_txt)
                    md_rows.append('| ' + ' | '.join(row_cells) + ' |')
                    if r_idx == 0:
                        md_rows.append('| ' + ' | '.join(['---'] * len(row_cells)) + ' |')
                if md_rows:
                    text_parts.append("\n" + "\n".join(md_rows) + "\n")
    except Exception as e:
        print(f'python-docx extraction failed: {e}, using zipfile fallback...')
        import zipfile
        import xml.etree.ElementTree as ET

        try:
            with zipfile.ZipFile(docx_path) as z:
                xml_content = z.read('word/document.xml')
            tree = ET.fromstring(xml_content)
            ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
            for p in tree.findall('.//w:p', ns):
                p_text = ''.join(node.text for node in p.findall('.//w:t', ns) if node.text)
                if p_text.strip():
                    text_parts.append(p_text.strip())
        except Exception as fallback_err:
            print(f'zipfile fallback failed: {fallback_err}')

    return "\n\n".join(text_parts).strip()


def _parse_pdf2md_json_response(text_response: str, full_text: str) -> Optional[Dict]:
    """Parse JSON response from LLM (DeepSeek or Groq) and post-process problems."""
    cleaned = text_response.strip()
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
        re.sub(r'\\(?![\\"/bfnrt]|u[0-9a-fA-F]{4})', r"\\\\", cleaned),
        re.sub(r'\\(?![\\"/bfnrt])', r"\\\\", cleaned),
    ]:
        try:
            result = json.loads(cand)
            if result:
                break
        except Exception:
            pass

    if not result:
        return None

    if isinstance(result, dict):
        probs = result.get("problems", [])
        exam_info_raw = result.get("exam_info", {})
    elif isinstance(result, list):
        probs = result
        exam_info_raw = {}
    else:
        probs = []
        exam_info_raw = {}

    if not probs:
        return None

    heur = extract_exam_info_heuristic(full_text)
    groq_year = exam_info_raw.get("year")
    actual_year = None
    # Prioritize heuristic year extracted directly from regex in header (e.g. 2024 - 2025 -> 2025)
    if heur.get("year"):
        actual_year = int(heur["year"])
    elif groq_year:
        try:
            gy = int(groq_year)
            if str(gy) in full_text:
                actual_year = gy
        except Exception:
            pass
    if not actual_year:
        actual_year = 2025

    final_cat = exam_info_raw.get("category") or heur["category"]
    final_org = exam_info_raw.get("organizer") or heur["organizer"]
    final_sy = exam_info_raw.get("school_year") or heur.get("school_year")
    fmt_title, fmt_code = format_exam_title_and_code(final_cat, actual_year, final_org, school_year=final_sy)

    exam_info = {
        "code": fmt_code,
        "title": fmt_title,
        "category": final_cat,
        "year": actual_year,
        "school_year": final_sy or f"{actual_year - 1} - {actual_year}",
        "organizer": final_org,
        "scope": exam_info_raw.get("scope") or heur["scope"],
    }

    for p in probs:
        raw_md = str(p.get("markdown", "") or "")
        iter_u = 0
        while "\\n" in raw_md and iter_u < 5:
            raw_md = raw_md.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t")
            iter_u += 1

        c = re.sub(r"[^A-Za-z0-9_-]", "", str(p.get("code", "")).strip().upper()) or "BAI"
        raw_title = str(p.get("title") or "").strip()
        clean_title = re.sub(r"\s*\(\s*(?:\d+[,\.]\d+|\d+)\s*(?:điểm|đ)\s*\)\s*", " ", raw_title, flags=re.I)
        clean_title = re.sub(r"\s+([.:])", r"\1", clean_title)
        clean_title = re.sub(r"\s*-\s*", " - ", clean_title)
        clean_title = re.sub(r"\s{2,}", " ", clean_title)
        clean_title = re.sub(r"^((?:Bài|Câu|BÀI|CÂU|Problem|Task)\s*\d+)\s+([A-Za-zÀ-ỹ0-9])", r"\1: \2", clean_title).strip()

        diff = str(p.get("difficulty", "easy")).lower().strip()
        if diff not in ["easy", "medium", "hard"]:
            diff = "easy"
        cat = str(p.get("category", "")).strip()
        if not cat or cat in ["Chưa phân loại", "Toán học", "Mảng & Chuỗi", "Quy hoạch động"]:
            cat = exam_info["category"]

        yr = actual_year

        p["code"] = c
        p["title"] = clean_title or raw_title or c
        p["difficulty"] = diff
        p["category"] = cat
        p["year"] = yr
        p["tags"] = f"{yr}, {exam_info['organizer']}, {cat}"
        p["io_filename"] = normalize_io_slug(p.get("io_filename"), c)
        p["markdown"] = sanitize_markdown_output(raw_md, p["io_filename"])

    return {
        "exam_info": exam_info,
        "problems": probs,
    }


def extract_pdf_with_groq(pdf_path: str, api_key: str) -> List[Dict]:
    """Call DeepSeek (unlimited) or Groq to parse extracted contest PDF or DOCX text."""
    is_docx = pdf_path.lower().endswith(".docx")
    if is_docx:
        full_text = extract_text_from_docx(pdf_path)
        if not full_text.strip():
            raise ValueError("Không trích xuất được văn bản từ file Word (.docx). File có thể bị trống hoặc lỗi.")
        full_text = strip_student_pii(full_text)
    else:
        reader = pypdf.PdfReader(pdf_path)
        full_text = "\n".join(page.extract_text() or "" for page in reader.pages)
        if not full_text.strip():
            raise ValueError("Không trích xuất được văn bản từ PDF; Groq/DeepSeek không nhận PDF scan chưa OCR")

        # Clean headers, footers, student PII, and unglue glyph extraction artifacts
        full_text = strip_student_pii(normalize_pdf_text(full_text))

    validate_no_remaining_pii(full_text)

    prompt = r"""Bạn là một chuyên gia chuyển đổi đề thi Tin học học sinh giỏi / Competitive Programming từ tài liệu (PDF hoặc Word .docx) sang Markdown chuẩn KaTeX LaTeX.
Nhiệm vụ của bạn:
1. Đọc toàn bộ nội dung tài liệu đề thi.
2. Tách từng bài thi (Bài 1, Bài 2, Bài 3, Bài 4... hoặc Câu 1, Câu 2...).
3. Với mỗi bài, tạo nội dung Markdown hoàn chỉnh tuân thủ tuyệt đối các quy tắc sau:

QUY TẮC 1 - GIỮ NGUYÊN 100% VĂN BẢN GỐC, TUYỆT ĐỐI KHÔNG TÓM TẮT:
- Giữ nguyên 100% từng câu chữ, toàn bộ mô tả, câu chuyện mở đầu của đề bài (ví dụ: 'Tài là học sinh giỏi toán và ham học hỏi...'). TUYỆT ĐỐI KHÔNG ĐƯỢC tóm tắt hay tự ý viết lại lời dẫn.
- BẮT BUỘC đặt toàn bộ phần dẫn truyện / bối cảnh này ngay dưới tiêu đề `### [Tiêu đề gốc]`, TRƯỚC tiêu đề `#### Yêu cầu`. TUYỆT ĐỐI KHÔNG ĐƯỢC BỎ QUA câu chuyện dẫn nhập hoặc nhập nó vào Yêu cầu.
- Giữ nguyên toàn bộ các mục: Lời dẫn, Yêu cầu, Dữ liệu vào, Kết quả, Ví dụ, Ràng buộc / Giới hạn / Subtask.

QUY TẮC 2 - CÔNG THỨC TOÁN LATEX KATEX CHUẨN XÁC:
- MỌI biến số, công thức, số mũ, dãy số, bất đẳng thức PHẢI được bọc trong LaTeX math `$ ... $`:
  + Biến đơn và biểu thức: `$n$`, `$m$`, `$k$`, `$i$`, `$j$`, `$a_i$`, `$a_j$`, `$a_i + a_j$`, `$1 \le i < j \le n$`, `$1 \le a_i \le 10^6$`.
  + Dãy số: `$a_1, a_2, \dots, a_n$` (TUYỆT ĐỐI KHÔNG viết dạng chữ thường như a1, a_2, ..., an).
  + Lũy thừa: `$10^3$`, `$10^6$`, `$10^9$`, `$10^{12}$`, `$10^{18}$`.
  + Phép toán: `$1 < n \le 10^6$`, `$k \times k$`, `$m \times n$`.
- TUYỆT ĐỐI KHÔNG chuyển đổi tên người hoặc từ ngữ tiếng Việt như "An", "Em", "In", "Nam", "Lan" thành công thức toán như `$A_n$` hay `$E_m$`.

QUY TẮC 3 - CẤU TRÚC ĐỊNH DẠNG TỪNG BÀI:
Mỗi bài gồm đầy đủ các mục theo thứ tự:
### [Tiêu đề chuẩn, ví dụ: ### Bài 1: Cặp số đặc biệt]

*QUY TẮC BẮT BUỘC VỀ TIÊU ĐỀ BÀI:*
- TUYỆT ĐỐI KHÔNG đưa số điểm (ví dụ: '(4 điểm)', '(4,0 điểm)', '(3 điểm)', '(4đ)') vào dòng tiêu đề `### Bài X...` hay vào trường "title".
- Tiêu đề CHỈ gồm số thứ tự bài và tên bài, ngăn cách bằng dấu hai chấm ':'. Ví dụ: `### Bài 1: Cặp số đặc biệt` hoặc `### Bài 2: Bánh kem` (TUYỆT ĐỐI KHÔNG viết `### Bài 1 (4 điểm): ...`).

[Toàn bộ văn bản mô tả, câu chuyện đề bài từ bản gốc giữ nguyên 100%]

#### Yêu cầu
[Yêu cầu chi tiết của bài toán]

#### Dữ liệu vào
[Mô tả chi tiết cấu trúc dữ liệu vào của bài theo đúng đề gốc. Nếu đề bài yêu cầu đọc từ file, ghi rõ tên file bọc trong backtick (ví dụ: `CAPSO.INP` cho bài CAPSO, `TRANH.INP` cho bài TRANH... dùng đúng mã file thực tế của từng bài); nếu đọc từ luồng chuẩn thì ghi: Đọc từ bàn phím chuẩn (stdin)]

#### Kết quả
[Mô tả chi tiết cấu trúc kết quả ra của bài theo đúng đề gốc. Nếu đề bài yêu cầu ghi ra file, ghi rõ tên file bọc trong backtick (ví dụ: `CAPSO.OUT` cho bài CAPSO, `TRANH.OUT` cho bài TRANH... dùng đúng mã file thực tế của từng bài); nếu ghi ra luồng chuẩn thì ghi: Ghi ra màn hình chuẩn (stdout)]

#### Ví dụ
BẢNG TEST VÍ DỤ BẮT BUỘC ĐỊNH DẠNG BẢNG MARKDOWN:
(Cột tiêu đề bắt buộc dùng đúng tên file thực tế của từng bài tương ứng, ví dụ `CAPSO.INP` và `CAPSO.OUT` cho bài CAPSO, `TRANH.INP` và `TRANH.OUT` cho bài TRANH; nếu bài dùng stdin/stdout thì ghi `stdin` và `stdout`)
| `CAPSO.INP` | `CAPSO.OUT` | Giải thích |
| :- | :- | :- |
| 7<br>3 6 8 5 3 5 7 | 6 | 6 cặp số tìm được có chỉ số là: (1, 2),(1, 5)... |
| 5<br>5 6 8 4 3 | 3 | 3 cặp số tìm được có chỉ số là: (1, 4)... |

*LƯU Ý BẢNG VÍ DỤ:
- Nếu test case gồm nhiều dòng, BẮT BUỘC DÙNG THẺ `<br>` ĐỂ XUỐNG DÒNG trong ô bảng (ví dụ: `7<br>3 6 8 5 3 5 7`). TUYỆT ĐỐI KHÔNG ghi ký tự `\\n` hay `\n` trong bảng.
- Dưới tiêu đề `#### Ví dụ` chỉ có bảng Markdown, KHÔNG ghi thêm dòng chữ "Ví dụ:".
- Tiêu đề cột input và output PHẢI dùng mã file thực tế của bài đó (ví dụ `CAPSO.INP` và `CAPSO.OUT` cho bài CAPSO, hoặc `stdin` và `stdout` nếu dùng luồng chuẩn).
- NẾU GẶP FILE PDF SCAN HOẶC OCR CÓ BẢNG BỊ NHIỄU (như 'oF saaaia', 'l1 4', 'ì " 1 0'):
  + BẮT BUỘC bạn phải đọc kỹ phần "Giải thích" (cột Giải thích hoặc mục Giải thích test bên dưới) và logic bài toán để tái lập ĐÚNG CHÍNH XÁC các số trong bảng ví dụ.
  + Dữ liệu input và output trong bảng ví dụ PHẢI hoàn toàn khớp 100% với lời giải thích và logic bài toán.
  + Số lượng phần tử của mảng ở dòng 2 PHẢI bằng đúng số n ở dòng 1.
  + TUYỆT ĐỐI KHÔNG để xảy ra mâu thuẫn giữa dữ liệu ví dụ và phần giải thích.

#### Giới hạn
[Toàn bộ phần Ràng buộc / Giới hạn / Subtask, ví dụ:]
- **60% số điểm:** Tương ứng số test có $1 < n \le 10^3$.
- **40% số điểm:** Tương ứng số test khác có $10^3 < n \le 10^6$.

*LƯU Ý ĐẶC BIỆT VỀ RÀNG BUỘC:* Phần Ràng buộc / Subtask của bài có thể nằm ở trang sau trong PDF, BẮT BUỘC PHẢI lấy đầy đủ đưa vào mục `#### Giới hạn` của bài đó, KHÔNG ĐƯỢC BỎ SÓT!

QUY TẮC 4 - TỰ ĐỘNG PHÂN TÍCH THÔNG TIN KỲ THI (ĐỢT THI & NĂM THI):
1. Thông tin kỳ thi (exam_info):
   - Đọc kỹ phần tiêu đề / mở đầu của đề thi trong PDF để trích xuất:
     + "title": Tên đề thi BẮT BUỘC định dạng theo chuẩn:
       "<Đợt thi (HSG / TS10 / etc)> | <Năm học thi (2025 - 2026 / etc)> | Tỉnh / Thành phố <Tỉnh / Thành phố (Quảng Ninh / Bắc Ninh / etc)>"
       (ví dụ: "TS10 | 2025 - 2026 | Tỉnh / Thành phố Bắc Ninh", "HSG THCS | 2025 - 2026 | Tỉnh / Thành phố Quảng Ninh", "Chọn ĐT | 2024 - 2025 | Tỉnh / Thành phố Đà Nẵng", "Đề luyện Đội tuyển | 2025 - 2026 | Tỉnh / Thành phố Quảng Ninh").
     + "category": Đợt thi chuẩn, BẮT BUỘC chọn 1 trong các giá trị:
       "Tuyển sinh 10 Chuyên" (nếu là thi vào 10 chuyên Tin)
       "HSG THPT" (nếu là HSG tỉnh/thành phố THPT, HSG cấp tỉnh)
       "HSG THCS" (nếu là HSG cấp huyện/tỉnh THCS, lớp 8, lớp 9)
       "Chọn Đội tuyển" (nếu là chọn ĐTQG dự thi quốc gia / quốc tế)
       "Đề luyện Đội tuyển" (nếu là đề luyện tập, đề tập huấn đội tuyển)
       "Duyên hải Bắc Bộ" (nếu là Duyên hải & ĐBB)
       "Trại hè Hùng Vương" (nếu là Trại hè Hùng Vương)
       "Olympic 30/4" (nếu là Olympic 30/4)
       "Tin học trẻ" (nếu là Tin học trẻ)
       "Khác"
     + "year": Năm thi (số nguyên, ví dụ: 2025, 2024, 2023...).
       QUY TẮC BẮT BUỘC VỀ NĂM THI:
       - Nếu đề ghi "Năm học 2024 - 2025" (hoặc 2024-2025) -> BẮT BUỘC lấy năm kết thúc là 2025.
       - Nếu đề ghi "Năm học 2023 - 2024" (hoặc 2023-2024) -> BẮT BUỘC lấy năm kết thúc là 2024.
       - Nếu đề ghi "Năm học 2025 - 2026" (hoặc 2025-2026) -> lấy 2026.
       - TUYỆT ĐỐI KHÔNG tự suy diễn năm 2026 khi văn bản đề thi ghi năm học 2024-2025. Chỉ lấy năm có trong đề.
     + "organizer": Nơi tổ chức / Tỉnh thành (ví dụ: "Bắc Ninh", "Hải Phòng", "Quảng Ninh", "Hà Nội"...).
     + "scope": Phạm vi (thường trùng với organizer hoặc "Toàn quốc").

2. Với từng bài tập (problems):
   - "code": Mã bài viết hoa không dấu (ví dụ: "CAPSO", "TRANH", "THUONG").
   - "io_filename": Tên file không có đuôi .INP/.OUT, BẮT BUỘC VIẾT HOA TOÀN BỘ (ví dụ: "CAPSO", "TRANH", "THUONG").
   - "category": Đợt thi của bài (chính là đợt thi ở trên: ví dụ "Tuyển sinh 10 Chuyên" hoặc "HSG THPT").
   - "year": Năm thi của đề (ví dụ: 2025).
   - "difficulty": "easy" (Dễ), "medium" (Trung bình), hoặc "hard" (Khó).
   - "tags": Gợi ý tag gồm năm, tỉnh, đợt thi (ví dụ: "2025, Bắc Ninh, HSG").

QUY TẮC 5 - SCHEMA JSON TRẢ VỀ:
Trả về DUY NHẤT một đối tượng JSON hợp lệ theo schema sau (không thêm chữ gì ngoài JSON, không thêm markdown code blocks):
{
  "exam_info": {
    "title": "TS10 | 2025 - 2026 | Tỉnh / Thành phố Bắc Ninh",
    "category": "Tuyển sinh 10 Chuyên",
    "year": 2025,
    "organizer": "Bắc Ninh",
    "scope": "Bắc Ninh"
  },
  "problems": [
    {
      "code": "CAPSO",
      "title": "Cặp số đặc biệt",
      "title_en": "Special Pairs",
      "io_filename": "CAPSO",
      "difficulty": "easy",
      "category": "Tuyển sinh 10 Chuyên",
      "year": 2025,
      "tags": "2025, Bắc Ninh, TS10",
      "points": 30.0,
      "markdown": "### Bài 1: Cặp số đặc biệt\\n\\n...",
      "markdown_en": "### Problem 1: Special Pairs\\n\\n..."
    }
  ]
}
- BẮT BUỘC bổ sung `"title_en"` (tên bài bằng tiếng Anh) và `"markdown_en"` (bản dịch tiếng Anh chuẩn Competitive Programming của toàn bộ `"markdown"`, giữ nguyên 100% công thức LaTeX, bảng Ví dụ, tên file `.INP`/`.OUT` và các ràng buộc).
- Các ký tự gạch chéo ngược LaTeX (như \\le, \\ge, \\dots, \\times) bên trong chuỗi JSON phải được escape bằng hai dấu gạch chéo ngược (\\\\) để chuỗi JSON luôn hợp lệ.
"""

    def _collect_groq_keys():
        all_raw = f"{api_key or ''},{os.getenv('GROQ_API_KEY', '')},{os.getenv('DEEPSEEK_API_KEY', '')},{_DEFAULT_GROQ_API_KEY}"
        found = []
        for token in all_raw.split(","):
            s = token.strip()
            if s and s.startswith("gsk_") and s not in found:
                found.append(s)
        return found

    def _collect_deepseek_keys():
        all_raw = f"{api_key or ''},{os.getenv('DEEPSEEK_API_KEY', '')},{os.getenv('GROQ_API_KEY', '')},{_DEFAULT_DEEPSEEK_API_KEY}"
        found = []
        for token in all_raw.split(","):
            s = token.strip()
            if s and s.startswith("sk-") and s not in found:
                found.append(s)
        return found

    # 1. Định nghĩa hàm gọi DeepSeek AI (Dự phòng ổn định, không giới hạn token)
    def _call_deepseek():
        ds_keys = _get_rotated_keys(_collect_deepseek_keys())
        if not ds_keys:
            return None

        ds_base = os.getenv("DEEPSEEK_BASE_URL") or _DEFAULT_DEEPSEEK_BASE_URL or "https://1gw.gwai.cloud/v1"
        ds_url = ds_base.rstrip("/") + "/messages"
        ds_model = os.getenv("DEEPSEEK_MODEL") or _DEFAULT_DEEPSEEK_MODEL or "deepseek-v4.1-flash"
        print(f"Đang bóc tách đề thi PDF bằng DeepSeek AI ({ds_model}, {len(ds_keys)} keys xoay vòng)...")

        for cur_ds_key in ds_keys:
            try:
                ds_payload = {
                    "model": ds_model,
                    "max_tokens": 8192,
                    "thinking": {"type": "disabled"},
                    "system": "Bạn là chuyên gia bóc tách đề thi tin học thành JSON hợp lệ. Trả về DUY NHẤT một đối tượng JSON hợp lệ theo schema yêu cầu.",
                    "messages": [
                        {
                            "role": "user",
                            "content": f"{prompt}\n\nNội dung PDF:\n---\n{full_text}\n---",
                        }
                    ],
                }
                ds_req = urllib.request.Request(
                    ds_url,
                    data=json.dumps(ds_payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "x-api-key": cur_ds_key,
                        "anthropic-version": "2023-06-01",
                        "User-Agent": "curl/8.7.1",
                    },
                )
                with urllib.request.urlopen(ds_req, timeout=120) as resp:
                    ds_data = json.loads(resp.read().decode("utf-8"))
                    text_response = ""
                    for item in ds_data.get("content", []):
                        if item.get("type") == "text":
                            text_response = item.get("text", "")
                            break
                    if text_response.strip():
                        parsed_res = _parse_pdf2md_json_response(text_response, full_text)
                        if parsed_res:
                            print(f"✓ Bóc tách đề thi thành công bằng DeepSeek AI (key ...{cur_ds_key[-6:]})!")
                            return parsed_res
            except Exception as ds_err:
                print(f"Lỗi khi gọi DeepSeek AI với key ...{cur_ds_key[-6:]}: {ds_err}")
                continue
        return None

    # 2. Định nghĩa hàm gọi Groq API (Siêu tốc LPU 1-2 giây)
    def _call_groq():
        url = "https://api.groq.com/openai/v1/chat/completions"
        configured_model = os.getenv("GROQ_MODEL") or _DEFAULT_GROQ_MODEL or "qwen/qwen3.8-27b"
        models_to_try = [
            "qwen/qwen3.8-27b",
            "openai/gpt-oss-20b",
            configured_model,
            "openai/gpt-oss-120b",
        ]
        candidates = []
        for m in models_to_try:
            if m and m not in candidates:
                candidates.append(m)

        groq_keys = _collect_groq_keys()
        if not groq_keys:
            return None

        keys_to_try = _get_rotated_keys(groq_keys)
        print(f"Đang bóc tách đề thi PDF siêu tốc bằng Groq AI ({len(keys_to_try)} keys xoay vòng, bắt đầu với ...{keys_to_try[0][-6:]})...")
        for current_key, model_name in [(k, m) for k in keys_to_try for m in candidates]:
            payload = {
                "model": model_name,
                "messages": [
                    {
                        "role": "user",
                        "content": f"{prompt}\n\nNội dung PDF:\n---\n{full_text}\n---",
                    }
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.1,
                "max_tokens": 32768 if "gpt-oss" in model_name else 16384,
            }
            if "gpt-oss" in model_name:
                payload["reasoning_effort"] = "low"

            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {current_key}",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                },
            )

            try:
                with urllib.request.urlopen(req, timeout=90) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    choice = data["choices"][0]
                    text_response = choice.get("message", {}).get("content") or ""
                    if not text_response.strip() and choice.get("message", {}).get("reasoning"):
                        text_response = choice["message"]["reasoning"]

                    if text_response.strip():
                        parsed_res = _parse_pdf2md_json_response(text_response, full_text)
                        if parsed_res:
                            print(f"✓ Bóc tách đề thi thành công bằng Groq AI ({model_name})!")
                            return parsed_res

                    print(f"Model {model_name} không trích xuất được bài tập nào, thử model tiếp theo...")
                    continue
            except urllib.error.HTTPError as e:
                error_body = ""
                try:
                    error_body = e.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                print(f"Groq model {model_name} HTTP {e.code}: {error_body or e.reason}, thử model tiếp theo...")
                continue
            except Exception as e:
                print(f"Groq model {model_name}: {e}, thử model tiếp theo...")
                continue
        return None

    # Thứ tự thực thi: Nếu người dùng nhập key sk- (DeepSeek) thì ưu tiên DeepSeek,
    # Ngược lại: Luôn ưu tiên Groq (siêu tốc 1-2s), nếu Groq lỗi hoặc hết lượt thì tự động chuyển sang DeepSeek
    user_prefers_deepseek = bool(api_key and str(api_key).strip().startswith("sk-"))
    if user_prefers_deepseek:
        res = _call_deepseek()
        if res:
            return res
        print("DeepSeek không thành công, chuyển sang dùng Groq...")
        res = _call_groq()
        if res:
            return res
    else:
        # Ưu tiên Groq trước (tốc độ siêu nhanh)
        res = _call_groq()
        if res:
            return res
        print("Groq không khả dụng hoặc chạm giới hạn, tự động chuyển sang DeepSeek AI...")
        res = _call_deepseek()
        if res:
            return res

    raise RuntimeError("Không thể trích xuất đề thi PDF từ cả Groq AI lẫn DeepSeek AI.")


def convert_pdf_to_markdown_files(
    pdf_path: str,
    output_dir: Optional[str] = None,
    api_key: Optional[str] = None,
    ) -> List[Dict]:
    """Main entrypoint: Converts a PDF file into individual <ProblemCode>.md files."""
    if not os.path.exists(pdf_path):
        raise FileNotFoundError(f"Không tìm thấy file: {pdf_path}")

    if not output_dir:
        output_dir = os.path.splitext(pdf_path)[0] + "_markdown"

    os.makedirs(output_dir, exist_ok=True)

    # DeepSeek or Groq is used for PDF extraction
    key = api_key or os.getenv("DEEPSEEK_API_KEY") or os.getenv("GROQ_API_KEY") or _DEFAULT_DEEPSEEK_API_KEY or _DEFAULT_GROQ_API_KEY
    if not key:
        raise ValueError("Thiếu API key. Hãy cấu hình DEEPSEEK_API_KEY hoặc GROQ_API_KEY trên server.")

    is_docx = pdf_path.lower().endswith(".docx")
    if is_docx:
        print("Đang phân tích file Word (.docx) bằng AI...")
    else:
        print("Đang phân tích PDF bằng AI...")
    extraction_res = extract_pdf_with_groq(pdf_path, api_key or "")
    if isinstance(extraction_res, dict):
        exam_info = extraction_res.get("exam_info", {})
        problems = extraction_res.get("problems", [])
    else:
        problems = extraction_res
        exam_info = {
            "title": "Đề thi mới",
            "category": "HSG THPT",
            "year": 2025,
            "organizer": "Toàn quốc",
            "scope": "Toàn quốc",
        }

    saved_files = []
    for p in problems:
        code = re.sub(r"[^A-Za-z0-9_-]", "", str(p["code"]).upper().strip()) or "BAI"
        io_name = normalize_io_slug(p.get("io_filename"), code)
        filename = f"{code}.md"
        filepath = os.path.join(output_dir, filename)

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(p["markdown"])

        saved_files.append({
            "code": code,
            "title": p.get("title", code),
            "title_en": p.get("title_en") or None,
            "io_filename": io_name,
            "difficulty": p.get("difficulty", "easy"),
            "category": p.get("category", exam_info.get("category", "HSG THPT")),
            "year": int(p.get("year") or exam_info.get("year") or 2025),
            "tags": p.get("tags", f"{exam_info.get('year', 2025)}, {exam_info.get('organizer', 'Toàn quốc')}"),
            "points": p.get("points", 100.0),
            "filename": filename,
            "filepath": filepath,
            "markdown": p["markdown"],
            "markdown_en": p.get("markdown_en") or None,
        })
        print(f"-> Đã xuất: {filepath} ({len(p['markdown'])} ký tự)")

    return {
        "exam_info": exam_info,
        "problems": saved_files,
    }


def translate_problem_to_english(title: str, statement_md: str) -> tuple[str, str]:
    """Translate a Vietnamese CP problem title + statement_md to English using Groq/DeepSeek, preserving LaTeX and I/O."""
    ds_key = os.getenv("DEEPSEEK_API_KEY") or _DEFAULT_DEEPSEEK_API_KEY
    groq_key = os.getenv("GROQ_API_KEY") or _DEFAULT_GROQ_API_KEY
    if not ds_key and not groq_key:
        return title, statement_md

    prompt = (
        "Translate the following Vietnamese Competitive Programming problem title and Markdown statement into natural, concise English.\n"
        "RULES:\n"
        "1. Preserve ALL LaTeX/KaTeX math ($...$, $$...$$) exactly.\n"
        "2. Preserve ALL Markdown tables, sample inputs/outputs, and file names (*.INP, *.OUT) exactly.\n"
        "3. Translate section headings naturally (Yêu cầu -> Task, Dữ liệu vào -> Input, Kết quả -> Output, Ví dụ -> Example, Giải thích -> Explanation, Giới hạn -> Constraints).\n"
        "4. Return ONLY valid JSON: {\"title_en\": \"...\", \"statement_md_en\": \"...\"}\n\n"
        f"Title: {title}\n\nStatement:\n{statement_md}"
    )

    def _parse_tr(content: str) -> Optional[tuple[str, str]]:
        cleaned = re.sub(r"<think>[\s\S]*?</think>", "", content or "", flags=re.I).strip()
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I).strip()
        parsed = json.loads(cleaned)
        t_en = str(parsed.get("title_en") or "").strip() or title
        s_en = str(parsed.get("statement_md_en") or "").strip() or statement_md
        return t_en, s_en

    groq_keys = [k.strip() for k in (groq_key or "").split(",") if k.strip()]
    ds_keys = [k.strip() for k in (ds_key or "").split(",") if k.strip()]

    if groq_keys:
        g_model = os.getenv("GROQ_MODEL") or _DEFAULT_GROQ_MODEL or "qwen/qwen3.8-27b"
        models = [m for m in dict.fromkeys([g_model, "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]) if m]
        for k in _get_rotated_keys(groq_keys):
            for model_name in models:
                try:
                    payload = {
                        "model": model_name,
                        "messages": [{"role": "user", "content": prompt}],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.1,
                        "max_tokens": 8192,
                    }
                    if "gpt-oss" in model_name:
                        payload["reasoning_effort"] = "low"
                    req = urllib.request.Request(
                        "https://api.groq.com/openai/v1/chat/completions",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {k}",
                            "User-Agent": "Mozilla/5.0",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        raw = json.loads(resp.read().decode("utf-8"))
                    content = raw["choices"][0]["message"].get("content") or ""
                    res = _parse_tr(content)
                    if res:
                        return res
                except Exception as e:
                    print(f"[translate_en] Groq {model_name} failed: {e}")
                    continue

    if ds_keys:
        ds_base = (os.getenv("DEEPSEEK_BASE_URL") or _DEFAULT_DEEPSEEK_BASE_URL or "https://1gw.gwai.cloud/v1").rstrip("/")
        ds_model = os.getenv("DEEPSEEK_MODEL") or _DEFAULT_DEEPSEEK_MODEL or "deepseek-v4.1-flash"
        for k in _get_rotated_keys(ds_keys):
            try:
                payload = {
                    "model": ds_model,
                    "max_tokens": 8192,
                    "thinking": {"type": "disabled"},
                    "system": "Return ONLY valid JSON with keys title_en and statement_md_en.",
                    "messages": [{"role": "user", "content": prompt}],
                }
                req = urllib.request.Request(
                    f"{ds_base}/messages",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "x-api-key": k,
                        "anthropic-version": "2023-06-01",
                        "User-Agent": "curl/8.7.1",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=45) as resp:
                    ds_data = json.loads(resp.read().decode("utf-8"))
                content = ""
                for item in ds_data.get("content", []):
                    if item.get("type") == "text":
                        content = item.get("text", "")
                        break
                res = _parse_tr(content)
                if res:
                    return res
            except Exception as e:
                print(f"[translate_en] DeepSeek failed: {e}")
                continue

    return title, statement_md
