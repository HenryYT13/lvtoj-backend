"""Export problems / exams to Word (.docx) and Themis test package (.zip)."""

import io
import re
import zipfile
from typing import List

from docx import Document
from docx.shared import Pt


_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_INLINE = re.compile(r"(\$\$.+?\$\$|\$[^$\n]+?\$|\*\*.+?\*\*|`[^`\n]+`|\*[^*\n]+?\*)")


def _clean(t) -> str:
    return _BAD_XML.sub("", str(t or ""))


def _omml(latex: str):
    """LaTeX -> Word native equation element (None if conversion fails)."""
    try:
        import latex2mathml.converter as l2m
        import mathml2omml
        from docx.oxml import parse_xml

        omml = mathml2omml.convert(l2m.convert(latex.strip()))
        ns = 'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        return parse_xml(omml.replace("<m:oMath>", f"<m:oMath {ns}>", 1))
    except Exception:
        return None


def _add_inline(par, text: str):
    for part in _INLINE.split(_clean(text)):
        if not part:
            continue
        if part.startswith("$$") and part.endswith("$$") and len(part) > 4:
            el = _omml(part[2:-2])
            if el is not None:
                par._p.append(el)
            else:
                par.add_run(part[2:-2]).italic = True
        elif part.startswith("$") and part.endswith("$") and len(part) > 2:
            el = _omml(part[1:-1])
            if el is not None:
                par._p.append(el)
            else:
                par.add_run(part[1:-1]).italic = True
        elif part.startswith("**") and part.endswith("**") and len(part) > 4:
            par.add_run(part[2:-2]).bold = True
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            r = par.add_run(part[1:-1])
            r.font.name = "Consolas"
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            par.add_run(part[1:-1]).italic = True
        else:
            par.add_run(part)


def add_markdown(doc, md: str):
    """Render Markdown (+ LaTeX $..$ / $$..$$) into the docx with native Word equations."""
    lines = _clean(md).replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        st = line.strip()
        if st.startswith("```"):
            buf = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            par = doc.add_paragraph()
            r = par.add_run("\n".join(buf))
            r.font.name = "Consolas"
            r.font.size = Pt(10)
        elif st.startswith("$$"):
            body = st
            if not (st.endswith("$$") and len(st) > 4):
                buf = [st[2:]]
                i += 1
                while i < len(lines) and "$$" not in lines[i]:
                    buf.append(lines[i])
                    i += 1
                if i < len(lines):
                    buf.append(lines[i].split("$$")[0])
                body = "$$" + "\n".join(buf) + "$$"
            par = doc.add_paragraph()
            par.alignment = 1
            _add_inline(par, body)
        elif not st:
            pass
        elif re.match(r"^#{1,6} ", st):
            lvl = len(st) - len(st.lstrip("#"))
            h = doc.add_heading(level=min(max(lvl, 1), 4))
            _add_inline(h, st[lvl:].strip())
        elif st.startswith(("- ", "* ", "+ ")):
            par = doc.add_paragraph(style="List Bullet")
            _add_inline(par, st[2:])
        elif re.match(r"^\d+[.)] ", st):
            par = doc.add_paragraph(style="List Number")
            _add_inline(par, re.sub(r"^\d+[.)] ", "", st))
        else:
            par = doc.add_paragraph()
            _add_inline(par, st)
        i += 1


def build_problems_docx(problems: List, doc_title: str = "Đề thi LVTOJ") -> bytes:
    """Render Problem ORM objects into a .docx (Markdown + LaTeX -> native Word equations)."""
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Times New Roman"
    style.font.size = Pt(12)

    h = doc.add_heading(_clean(doc_title), level=0)
    h.alignment = 1

    for idx, p in enumerate(problems):
        if idx > 0:
            doc.add_page_break()
        io_name = _clean(getattr(p, "io_filename", None) or p.code or "BAI").upper()
        doc.add_heading(_clean(f"{p.code} — {p.title}"), level=1)
        meta = doc.add_paragraph()
        run_m = meta.add_run(
            f"File dữ liệu: {io_name}.INP / {io_name}.OUT   |   "
            f"Giới hạn thời gian: {p.time_limit_ms} ms   |   "
            f"Giới hạn bộ nhớ: {p.memory_limit_mb} MB   |   "
            f"Điểm: {float(p.points or 0):g}"
        )
        run_m.italic = True
        run_m.font.size = Pt(10)

        add_markdown(doc, p.statement_md or "")

        samples = [tc for tc in (p.test_cases or []) if getattr(tc, "is_sample", False)]
        if not samples and (p.sample_input or p.sample_output):
            samples = [type("Sample", (), {"input_data": p.sample_input, "expected_output": p.sample_output})()]
        if samples:
            doc.add_heading("Ví dụ mẫu", level=3)
            tbl = doc.add_table(rows=1 + len(samples), cols=2)
            tbl.style = "Table Grid"
            tbl.rows[0].cells[0].text = f"{io_name}.INP"
            tbl.rows[0].cells[1].text = f"{io_name}.OUT"
            for r_idx, sp in enumerate(samples, 1):
                tbl.rows[r_idx].cells[0].text = _clean(sp.input_data)
                tbl.rows[r_idx].cells[1].text = _clean(sp.expected_output)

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
