"""Themis directory scanner and importer utility."""

import os
import re
from typing import Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Problem, TestCase

BAC_NINH_STATEMENTS = {
    "TONGUOC": {
        "title": "Tổng ước | HSG Bắc Ninh 2025 - 2026",
        "difficulty": "medium",
        "category": "Đề thi HSG Bắc Ninh 2025 - 2026",
        "points": 60.0,
        "time_limit_ms": 1000,
        "statement_md": """### Bài 1 (6,0 điểm). Tổng ước

Cho 3 số nguyên dương $a, b, c$ ($a, b, c \\le 10^{12}$). Gọi $T_a$ là tổng các ước số dương của số $a$; $T_b$ là tổng các ước số dương của số $b$; $T_c$ là tổng các ước số dương của số $c$.

**Yêu cầu:** Tìm giá trị lớn nhất trong 3 số $T_a, T_b, T_c$.

#### Dữ liệu vào
Đọc từ tệp văn bản `TONGUOC.INP` gồm 3 số $a, b, c$ ($a, b, c \\le 10^{12}$) cách nhau bởi dấu cách.

#### Kết quả
Ghi ra tệp văn bản `TONGUOC.OUT` một số duy nhất là kết quả tìm được.

#### Ví dụ

| TONGUOC.INP | TONGUOC.OUT | GIẢI THÍCH |
| :--- | :--- | :--- |
| `8 13 10` | `18` | Tổng các ước dương của 8 là 15<br>Tổng các ước dương của 13 là 14<br>Tổng các ước dương của 10 là 18<br>$\\to$ Tổng ước lớn nhất là 18 |

#### Giới hạn
- **Subtask 1 (70% số điểm):** $a, b, c \\le 10^6$;
- **Subtask 2 (30% số điểm):** $a, b, c \\le 10^{12}$.
""",
    },
    "NGUYENTO": {
        "title": "Nguyên tố | HSG Bắc Ninh 2025 - 2026",
        "difficulty": "medium",
        "category": "Đề thi HSG Bắc Ninh 2025 - 2026",
        "points": 60.0,
        "time_limit_ms": 1500,
        "statement_md": """### Bài 2 (6,0 điểm). Nguyên tố

Số nguyên tố là số nguyên dương lớn hơn 1 và có đúng hai ước số dương là 1 và chính nó. Một số nguyên $x$ được gọi là **số nguyên tố đặc biệt** nếu $x$ là số nguyên tố và số viết ngược lại của $x$ cũng là số nguyên tố.

*Ví dụ:* Số $13$ là số nguyên tố đặc biệt vì $13$ và $31$ đều là số nguyên tố; số $23$ không phải là số nguyên tố đặc biệt vì $23$ là số nguyên tố nhưng $32$ không phải là số nguyên tố.

Cho dãy số $A$ có $N$ phần tử nguyên $A_1, A_2, \\dots, A_N$ và một số nguyên dương $Q$.

**Yêu cầu:** Với mỗi cặp chỉ số $L, R$ ($1 \\le L \\le R \\le N$) trong $Q$ truy vấn, đếm số lượng số nguyên tố đặc biệt trong đoạn con $A_L, A_{L+1}, \\dots, A_R$.

#### Dữ liệu vào
Đọc từ tệp văn bản `NGUYENTO.INP` gồm:
- Dòng 1: Ghi 2 số nguyên dương $N, Q$ trong đó $N$ là số phần tử của dãy số $A$ và $Q$ là số truy vấn ($1 \\le N \\le 10^6; 1 \\le Q \\le 10^6$);
- Dòng 2: Ghi $N$ số nguyên $A_1, A_2, \\dots, A_N$ ($-10^7 \\le A_i \\le 10^7; i = 1, 2, \\dots, N$);
- $Q$ dòng tiếp theo, mỗi dòng ghi hai số nguyên dương $L, R$ ($1 \\le L \\le R \\le N$).

#### Kết quả
Ghi ra tệp văn bản `NGUYENTO.OUT` gồm $Q$ dòng, mỗi dòng ghi kết quả tìm được tương ứng với một cặp chỉ số $L, R$ trong tệp dữ liệu vào.

*Lưu ý: Các số trên cùng một dòng trong các tệp dữ liệu cách nhau bởi dấu cách.*

#### Ví dụ

| NGUYENTO.INP | NGUYENTO.OUT |
| :--- | :--- |
| `8 3`<br>`8 3 25 7 -5 13 2 -20`<br>`1 3`<br>`2 6`<br>`6 8` | `1`<br>`3`<br>`2` |

#### Giới hạn
- **Subtask 1 (40% số điểm):** $Q = 1; 1 \\le N \\le 10^3$;
- **Subtask 2 (30% số điểm):** $Q = 1; 1 \\le N \\le 10^6; 1 \\le A_i \\le 10^6; i = 1, 2, \\dots, N$;
- **Subtask 3 (30% số điểm):** $Q \\le 10^6; 1 \\le N \\le 10^6; A_i$ không có ràng buộc gì thêm.
""",
    },
    "DOIXUNG": {
        "title": "Đối xứng | HSG Bắc Ninh 2025 - 2026",
        "difficulty": "medium",
        "category": "Đề thi HSG Bắc Ninh 2025 - 2026",
        "points": 40.0,
        "time_limit_ms": 1000,
        "statement_md": """### Bài 3 (4,0 điểm). Đối xứng

Cho xâu ký tự $S$ chỉ gồm các kí tự in hoa, in thường, chữ số. Xâu con là xâu được lấy ra từ xâu $S$ một số ký tự liên tiếp. Xâu $S$ cũng được coi là xâu con của chính nó. Một xâu là đối xứng nếu đọc từ phải sang trái cũng thu được kết quả giống như đọc từ trái sang phải.

*Ví dụ:* Các xâu `"madam"`, `"IOI"`, `"aba1aba"` là các xâu đối xứng; các xâu `"Caab"`, `"92328"`, `"abda"` là các xâu không đối xứng.

**Yêu cầu:** Cho xâu $S$ có độ dài không quá $10^4$ kí tự chỉ gồm các kí tự in hoa, in thường, chữ số, tìm độ dài xâu con đối xứng dài nhất trong xâu $S$.

#### Dữ liệu vào
Đọc từ tệp văn bản `DOIXUNG.INP` chứa xâu ký tự $S$.

#### Kết quả
Ghi ra tệp văn bản `DOIXUNG.OUT` một số là kết quả cần tìm.

#### Ví dụ

| DOIXUNG.INP | DOIXUNG.OUT | GIẢI THÍCH |
| :--- | :--- | :--- |
| `Caaba1ababa` | `7` | Xâu con đối xứng dài nhất là xâu `aba1aba` có độ dài 7. |

#### Giới hạn
- **Subtask 1 (70% số điểm):** Xâu $S$ có không quá 500 kí tự;
- **Subtask 2 (30% số điểm):** Không có ràng buộc gì thêm.
""",
    },
    "XANHAT": {
        "title": "Xa nhất | HSG Bắc Ninh 2025 - 2026",
        "difficulty": "hard",
        "category": "Đề thi HSG Bắc Ninh 2025 - 2026",
        "points": 40.0,
        "time_limit_ms": 1000,
        "statement_md": """### Bài 4 (4,0 điểm). Xa nhất

Cuộc thi Robocon 2030 dự kiến tổ chức cuộc thi nhảy xa trên cọc cho các chiến binh rô bốt. Ban tổ chức cuộc thi quy định luật chơi được mô tả như sau:

Trên sa bàn có $N$ cọc được sắp xếp trên một đường thẳng, các cọc được đánh số từ trái sang phải theo thứ tự từ 1 đến $N$. Khoảng cách giữa các cọc là bằng nhau. Cọc thứ $i$ có chiều cao là $A_i$. Ban tổ chức cho trước một số nguyên $P$ không âm làm điều kiện ràng buộc giữa chiều cao của cọc đích và chiều cao của cọc xuất phát trong luật chơi. Mỗi rô bốt khi tham gia cuộc thi được thực hiện một bước nhảy.

Bước nhảy của rô bốt là 1 lần nhảy từ cọc xuất phát $i$ bất kì đến cọc đích $j$ thỏa mãn các điều kiện:
- $1 \\le i \\le j \\le N$;
- $A_j - A_i \\ge P$;

Khi đó $j - i$ gọi là độ dài của bước nhảy. Bước nhảy xa nhất là bước nhảy có độ dài lớn nhất. Các rô bốt có bước nhảy xa nhất được tham gia vòng chung kết của cuộc thi.

*Ví dụ:* Sa bàn với 6 cọc có chiều cao các cọc tương ứng $A = (4, 3, 7, 2, 6, 4)$, với $P = 3$ ta có các bước nhảy thỏa mãn là:
- Rô bốt nhảy từ cọc 1 sang cọc 3 có độ dài bước nhảy bằng 2;
- Rô bốt nhảy từ cọc 2 sang cọc 3 có độ dài bước nhảy bằng 1;
- Rô bốt nhảy từ cọc 2 sang cọc 5 có độ dài bước nhảy bằng 3;
$\\to$ Bước nhảy xa nhất có độ dài là 3.

**Yêu cầu:** Tìm độ dài bước nhảy xa nhất mà rô bốt có thể đạt được trong cuộc thi trên.

#### Dữ liệu vào
Đọc từ tệp văn bản `XANHAT.INP` có cấu trúc như sau:
- Dòng 1: Ghi 2 số nguyên $N$ và $P$ ($1 \\le N \\le 10^6; 0 \\le P \\le 10^9$);
- Dòng 2: Ghi $N$ số nguyên $A_1, A_2, \\dots, A_N$ ($0 \\le A_i \\le 10^9; i = 1, 2, \\dots, N$).

#### Kết quả
Ghi ra tệp văn bản `XANHAT.OUT` gồm một số nguyên duy nhất là độ dài bước nhảy xa nhất tìm được. Nếu không có bước nhảy nào thỏa mãn thì ghi kết quả bằng 0.

#### Ví dụ

| XANHAT.INP | XANHAT.OUT |
| :--- | :--- |
| `6 3`<br>`4 3 7 2 6 4` | `3` |
| `7 2`<br>`15 2 7 10 1 8 3` | `4` |

#### Giới hạn
- **Subtask 1 (60% số điểm):** $N \\le 2000$;
- **Subtask 2 (40% số điểm):** $N \\le 10^6$.
""",
    },
}


def natural_sort_key(s: str):
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r"(\d+)", s)]


def scan_problem_tests(folder_path: str) -> Tuple[Optional[str], List[Dict]]:
    """Scan a problem folder containing TestXX subdirectories or flat files."""
    test_cases: List[Dict] = []
    detected_io: Optional[str] = None

    if not os.path.exists(folder_path):
        return None, []

    entries = sorted(os.listdir(folder_path), key=natural_sort_key)
    subdirs = [
        d
        for d in entries
        if os.path.isdir(os.path.join(folder_path, d))
        and not d.startswith(".")
        and not d.startswith("all_test")
        and d != "__MACOSX"
    ]

    if subdirs:
        # Case A: Standard Themis format (Folder per test case: Test00, Test01, ...)
        for sdir in subdirs:
            spath = os.path.join(folder_path, sdir)
            files = os.listdir(spath)
            inps = [f for f in files if re.search(r"\.(inp|in|input)$", f, re.I)]
            outs = [f for f in files if re.search(r"\.(out|ans|output|ok)$", f, re.I)]

            if not inps or not outs:
                continue

            inp_file = inps[0]
            out_file = outs[0]

            if not detected_io:
                detected_io = re.sub(r"\.(inp|in|input)$", "", inp_file, flags=re.I).lower()

            try:
                with open(os.path.join(spath, inp_file), "r", encoding="utf-8", errors="replace") as f:
                    in_txt = f.read()
                with open(os.path.join(spath, out_file), "r", encoding="utf-8", errors="replace") as f:
                    out_txt = f.read()
            except Exception as e:
                continue

            is_sample = bool(re.search(r"^(test_?0*0|0|sample)$", sdir, re.I))
            test_cases.append(
                {
                    "name": sdir,
                    "input_data": in_txt,
                    "expected_output": out_txt,
                    "is_sample": is_sample,
                }
            )
    else:
        # Case B: Flat files (e.g. Test01.inp, Test01.out)
        groups = {}
        for fname in entries:
            m = re.match(r"^(.*?)\.(inp|in|input|out|ans|output|ok)$", fname, re.I)
            if not m:
                continue
            base, ext = m.group(1), m.group(2).lower()
            kind = "in" if ext in ("inp", "in", "input") else "out"
            groups.setdefault(base, {})[kind] = fname

        for base in sorted(groups.keys(), key=natural_sort_key):
            pair = groups[base]
            if "in" in pair and "out" in pair:
                try:
                    with open(os.path.join(folder_path, pair["in"]), "r", encoding="utf-8", errors="replace") as f:
                        in_txt = f.read()
                    with open(os.path.join(folder_path, pair["out"]), "r", encoding="utf-8", errors="replace") as f:
                        out_txt = f.read()
                    is_sample = bool(re.search(r"^(test_?0*0|0|sample)$", base, re.I))
                    test_cases.append(
                        {
                            "name": base,
                            "input_data": in_txt,
                            "expected_output": out_txt,
                            "is_sample": is_sample,
                        }
                    )
                except Exception as e:
                    pass

    # Ensure at least Test00 or first test is marked sample if none is
    if test_cases and not any(t["is_sample"] for t in test_cases):
        test_cases[0]["is_sample"] = True

    return detected_io, test_cases


def inspect_themis_directory(directory_path: str) -> Dict:
    """Inspect directory and return detected problems and test case counts without writing to DB."""
    if not os.path.exists(directory_path):
        raise ValueError(f"Đường dẫn không tồn tại: {directory_path}")

    entries = sorted(os.listdir(directory_path), key=natural_sort_key)
    subdirs = [
        d
        for d in entries
        if os.path.isdir(os.path.join(directory_path, d))
        and not d.startswith(".")
        and not d.startswith("all_test")
        and d != "__MACOSX"
    ]

    is_single_problem = any(re.match(r"^test\d+", d, re.I) for d in subdirs)

    problems_found = []
    if is_single_problem:
        prob_code = os.path.basename(directory_path.rstrip("/\\")).upper()
        detected_io, tests = scan_problem_tests(directory_path)
        if tests:
            problems_found.append({
                "code": prob_code,
                "path": directory_path,
                "io_filename": (detected_io or prob_code).upper(),
                "test_count": len(tests),
                "sample_count": sum(1 for t in tests if t["is_sample"]),
            })
    else:
        for d in subdirs:
            p_path = os.path.join(directory_path, d)
            detected_io, tests = scan_problem_tests(p_path)
            if tests:
                problems_found.append({
                    "code": d.upper(),
                    "path": p_path,
                    "io_filename": (detected_io or d).upper(),
                    "test_count": len(tests),
                    "sample_count": sum(1 for t in tests if t["is_sample"]),
                })

    return {
        "path": directory_path,
        "is_single_problem": is_single_problem,
        "count": len(problems_found),
        "problems": problems_found,
    }


def import_themis_contest_db(
    db: Session,
    directory_path: str,
    category: str = "Chưa phân loại",
    is_public: bool = True,
    default_difficulty: str = "medium",
    default_points: float = 100.0,
) -> List[Dict]:
    """Scan and import all problems and tests found in directory_path using the provided DB session."""
    info = inspect_themis_directory(directory_path)
    results = []

    for item in info["problems"]:
        code = item["code"]
        path = item["path"]
        detected_io, tests = scan_problem_tests(path)
        if not tests:
            continue

        p = db.scalar(select(Problem).where(Problem.code == code))
        preset = BAC_NINH_STATEMENTS.get(code, {})
        title = preset.get("title", f"{code}")
        diff = preset.get("difficulty", default_difficulty)
        cat = preset.get("category", category)
        pts = preset.get("points", default_points)
        tl = preset.get("time_limit_ms", 1000)
        md = preset.get("statement_md", f"### {title}\n\n*Đang cập nhật đề bài...*")

        sample_tc = next((t for t in tests if t["is_sample"]), tests[0])
        sample_in = sample_tc["input_data"]
        sample_out = sample_tc["expected_output"]

        if not p:
            p = Problem(
                code=code,
                title=title,
                statement_md=md,
                difficulty=diff,
                tags="HSG,Themis",
                category=cat,
                points=pts,
                is_public=is_public,
                time_limit_ms=tl,
                memory_limit_mb=256,
                io_filename=(detected_io or code).upper(),
                sample_input=sample_in,
                sample_output=sample_out,
            )
            db.add(p)
            db.flush()
        else:
            p.io_filename = (detected_io or p.io_filename or code).upper()
            p.sample_input = sample_in
            p.sample_output = sample_out
            if code in BAC_NINH_STATEMENTS:
                p.title = title
                p.statement_md = md
                p.category = cat
                p.points = pts
                p.time_limit_ms = tl

        p.test_cases = [
            TestCase(
                problem_id=p.id,
                input_data=tc["input_data"],
                expected_output=tc["expected_output"],
                is_sample=tc["is_sample"],
                order_index=i,
            )
            for i, tc in enumerate(tests)
        ]
        db.commit()

        results.append({
            "id": p.id,
            "code": p.code,
            "title": p.title,
            "io_filename": p.io_filename,
            "test_count": len(tests),
            "sample_count": sum(1 for t in tests if t["is_sample"]),
        })

    return results
