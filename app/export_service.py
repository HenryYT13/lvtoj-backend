"""Export problems / exams to Word (.docx) and Themis test package (.zip)."""

import io
import re
import zipfile
from typing import List

from docx import Document
from docx.shared import Pt


def build_problems_docx(problems: List, doc_title: str = "Đề thi LVTOJ") -> bytes:
    """Render one or more Problem ORM objects into a clean .docx Word document."""
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Times New Roman"
    style.font.size = Pt(12)

    h = doc.add_heading(doc_title, level=0)
    h.alignment = 1

    for idx, p in enumerate(problems):
        if idx > 0:
            doc.add_page_break()
        io_name = (getattr(p, "io_filename", None) or p.code or "BAI").upper()
        doc.add_heading(f"{p.code} — {p.title}", level=1)
        meta = doc.add_paragraph()
        run_m = meta.add_run(
            f"File dữ liệu: {io_name}.INP / {io_name}.OUT   |   "
            f"Giới hạn thời gian: {p.time_limit_ms} ms   |   "
            f"Giới hạn bộ nhớ: {p.memory_limit_mb} MB   |   "
            f"Điểm: {p.points:g}"
        )
        run_m.italic = True
        run_m.font.size = Pt(10)

        md = (p.statement_md or "").strip()
        for line in md.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#### "):
                doc.add_heading(stripped[5:].strip(), level=3)
            elif stripped.startswith("### "):
                doc.add_heading(stripped[4:].strip(), level=2)
            elif stripped.startswith("- ") or stripped.startswith("* "):
                clean = re.sub(r"\*\*(.*?)\*\*", r"\1", stripped[2:].strip())
                doc.add_paragraph(clean, style="List Bullet")
            else:
                clean = re.sub(r"\*\*(.*?)\*\*", r"\1", stripped)
                doc.add_paragraph(clean)

        samples = [tc for tc in (p.test_cases or []) if tc.is_sample]
        if not samples and (p.sample_input or p.sample_output):
            samples = [type("Sample", (), {"input_data": p.sample_input, "expected_output": p.sample_output})()]
        if samples:
            doc.add_heading("Ví dụ mẫu", level=3)
            tbl = doc.add_table(rows=1 + len(samples), cols=2)
            tbl.style = "Table Grid"
            tbl.rows[0].cells[0].text = f"{io_name}.INP"
            tbl.rows[0].cells[1].text = f"{io_name}.OUT"
            for r_idx, sp in enumerate(samples, 1):
                tbl.rows[r_idx].cells[0].text = sp.input_data or ""
                tbl.rows[r_idx].cells[1].text = sp.expected_output or ""

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf.getvalue()


def build_themis_zip(problems: List) -> bytes:
    """Package test cases for one or more problems in standard Themis directory structure."""
    buf = io.BytesIO()
    used_dirs = set()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in problems:
            base_name = re.sub(r"[^A-Za-z0-9_-]", "_", (p.io_filename or p.code or f"PROB_{p.id}").upper())
            dir_name = base_name
            suffix = 2
            while dir_name in used_dirs:
                dir_name = f"{base_name}_{suffix}"
                suffix += 1
            used_dirs.add(dir_name)

            io_base = re.sub(r"[^A-Za-z0-9_-]", "", (p.io_filename or p.code or "BAI").upper()) or "BAI"
            tcs = list(p.test_cases or [])
            if not tcs and (p.sample_input or p.sample_output):
                tcs = [type("Sample", (), {"input_data": p.sample_input or "", "expected_output": p.sample_output or ""})()]

            for t_idx, tc in enumerate(tcs, 1):
                t_folder = f"Test{t_idx:02d}"
                zf.writestr(f"{dir_name}/{t_folder}/{io_base}.INP", tc.input_data or "")
                zf.writestr(f"{dir_name}/{t_folder}/{io_base}.OUT", tc.expected_output or "")

    buf.seek(0)
    return buf.getvalue()
