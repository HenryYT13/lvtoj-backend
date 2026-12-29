"""Permanent, Deterministic Markdown & LaTeX Statement Integrity System for LVT Judge.

Pipeline:
  Problem content -> Block/Inline Markdown AST Parse -> Validate Markdown ->
  Validate LaTeX (per-expression AST & KaTeX command/env grammar) ->
  Detect discrepancies -> Safe deterministic normalization ->
  Render/AST re-verification & idempotency check -> Classify & Publish/Stage.

Key guarantees:
- Does NOT require the Docker/VPS Judge to be online.
- Never modifies problem meaning, numbers, constraints, sample values, or code blocks.
- Preserves Vietnamese Unicode, escaped `\\$`, URLs, and valid mathematical notation.
- Distinguishes `presentation_only` vs `semantic_risk` changes so formatting-only
  repairs never trigger test regeneration or submission rejudging.
- Uses optimistic concurrency locking (`source_content_hash`) so stale background
  jobs never overwrite concurrent admin edits.
- Stages repairs for active/finalized official contests requiring explicit admin approval.
"""

from datetime import datetime, timedelta
import difflib
import hashlib
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import (
    Problem,
    ProblemRevision,
    StatementIntegrityFinding,
    StatementRepairRevision,
    StatementValidationJob,
    SystemSetting,
    User,
)
from .test_integrity_service import (
    get_affected_contests,
    has_official_active_or_finalized_contest,
    maybe_enqueue_on_mutation,
)

AUTO_STATEMENT_VALIDATION_KEY = "auto_statement_validation"
STATEMENT_LAST_AUDIT_AT_KEY = "statement_integrity_last_audit_at"
RENDERER_CONFIG_VERSION = "katex-0.19.1-remark-math-6.0.0-gfm-4.0.1-v2"

_UNICODE_SUP = str.maketrans({
    "⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4",
    "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9",
    "⁺": "+", "⁻": "-",
})
_UNICODE_SUB = str.maketrans({
    "₀": "0", "₁": "1", "₂": "2", "₃": "3", "₄": "4",
    "₅": "5", "₆": "6", "₇": "7", "₈": "8", "₉": "9",
    "ᵢ": "i", "ⱼ": "j", "ₖ": "k", "ₙ": "n", "ₘ": "m",
})
_SUP_CHARS = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻"
_SUB_CHARS = "₀₁₂₃₄₅₆₇₈₉ᵢⱼₖₙₘ"

_LATEX_N_CMD_LOOKAHEAD = (
    r"(?:eq\b|e\b|u\b|abla\b|i\b|ot(?:in)?\b|eg\b|exists\b|ewline\b|"
    r"oindent\b|ormalsize\b|less\b|gtr\b|leq\b|geq\b|subseteq\b|supseteq\b|"
    r"mid\b|parallel\b|atural\b|cong\b|sim\b|approx\b|prec\b|succ\b|vdash\b|models\b)"
)

# KaTeX-supported environments (core competitive programming + math set)
KATEX_ENVIRONMENTS = {
    "cases", "dcases", "rcases", "drcases",
    "matrix", "pmatrix", "bmatrix", "Bmatrix", "vmatrix", "Vmatrix", "smallmatrix",
    "array", "subarray", "aligned", "align", "align*", "alignedat", "alignedat*",
    "gathered", "gather", "gather*", "split", "equation", "equation*",
}

# Comprehensive KaTeX-supported command allowlist (deterministic local verification)
KATEX_COMMANDS = {
    # Operators, relations, arrows
    "le", "leq", "leqslant", "ge", "geq", "geqslant", "ne", "neq", "equiv", "approx", "sim", "simeq", "cong",
    "lt", "gt", "ll", "gg", "prec", "succ", "preceq", "succeq", "propto", "perp", "parallel", "mid", "nmid",
    "times", "div", "cdot", "cdots", "dots", "ldots", "vdots", "ddots", "pm", "mp", "ast", "star", "circ", "bullet",
    "oplus", "otimes", "odot", "ominus", "oslash", "cap", "cup", "uplus", "sqcap", "sqcup", "vee", "wedge",
    "setminus", "wr", "amalg", "dagger", "ddagger", "bowtie", "triangleleft", "triangleright",
    "in", "notin", "ni", "subset", "subseteq", "supset", "supseteq", "nsubseteq", "nsupseteq", "emptyset", "varnothing",
    "forall", "exists", "nexists", "neg", "lnot", "land", "lor", "top", "bot", "vdash", "dashv", "models",
    "to", "gets", "rightarrow", "leftarrow", "leftrightarrow", "Rightarrow", "Leftarrow", "Leftrightarrow",
    "iff", "implies", "impliedby", "mapsto", "longmapsto", "longrightarrow", "longleftarrow", "longleftrightarrow",
    "Longrightarrow", "Longleftarrow", "Longleftrightarrow", "uparrow", "downarrow", "updownarrow", "nearrow", "searrow",
    # Fractions, roots, big operators, combinatorics, modular
    "frac", "dfrac", "tfrac", "cfrac", "sqrt", "binom", "dbinom", "tbinom", "choose",
    "sum", "prod", "coprod", "int", "iint", "iiint", "oint", "bigcup", "bigcap", "bigoplus", "bigotimes",
    "bigvee", "bigwedge", "biguplus", "bigsqcup", "limits", "nolimits", "substack",
    "mod", "bmod", "pmod", "pod",
    # Functions
    "sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh", "coth",
    "log", "ln", "lg", "exp", "min", "max", "inf", "sup", "lim", "limsup", "liminf", "arg", "deg", "det",
    "dim", "gcd", "lcm", "hom", "ker", "Pr", "sgn", "argmax", "argmin",
    # Delimiters & sizing
    "left", "right", "middle", "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr", "biggl", "biggr",
    "lfloor", "rfloor", "lceil", "rceil", "langle", "rangle", "lvert", "rvert", "lVert", "rVert", "vert", "Vert",
    "lbrace", "rbrace", "lbrack", "rbrack", "backslash",
    # Greek & symbols
    "alpha", "beta", "gamma", "delta", "epsilon", "varepsilon", "zeta", "eta", "theta", "vartheta", "iota",
    "kappa", "lambda", "mu", "nu", "xi", "pi", "varpi", "rho", "varrho", "sigma", "varsigma", "tau", "upsilon",
    "phi", "varphi", "chi", "psi", "omega",
    "Gamma", "Delta", "Theta", "Lambda", "Xi", "Pi", "Sigma", "Upsilon", "Phi", "Psi", "Omega",
    "infty", "nabla", "partial", "aleph", "hbar", "ell", "wp", "Re", "Im", "prime", "angle", "triangle",
    "square", "blacksquare", "diamond", "clubsuit", "diamondsuit", "heartsuit", "spadesuit", "checkmark",
    # Accents, fonts, text, spacing, formatting
    "text", "textrm", "textbf", "textit", "texttt", "textsf", "textup", "textnormal", "mbox", "hbox",
    "mathrm", "mathbf", "mathit", "mathsf", "mathtt", "mathcal", "mathbb", "mathfrak", "boldsymbol", "bm", "operatorname",
    "hat", "widehat", "tilde", "widetilde", "bar", "overline", "underline", "overbrace", "underbrace",
    "vec", "overrightarrow", "overleftarrow", "dot", "ddot", "acute", "grave", "breve", "check", "mathring",
    "overset", "underset", "stackrel", "cancel", "bcancel", "xcancel", "sout", "boxed", "color", "textcolor", "colorbox",
    "quad", "qquad", "enspace", "thinspace", "medspace", "thickspace", "negthinspace", "hspace", "vspace", "phantom", "hphantom", "vphantom",
    "displaystyle", "textstyle", "scriptstyle", "scriptscriptstyle",
    "begin", "end", "hline", "hdashline", "cr", "newline", "notag", "nonumber", "tag", "not",
    "tiny", "scriptsize", "footnotesize", "small", "normalsize", "large", "Large", "LARGE", "huge", "Huge",
    "and", "or",
}

# Dangerous / unsupported raw LaTeX / TeX primitives that must ALWAYS be rejected
FORBIDDEN_LATEX_COMMANDS = {
    "write18", "input", "include", "openin", "openout", "read", "catcode", "def", "gdef", "edef", "xdef",
    "let", "newcommand", "renewcommand", "href", "htmlClass", "htmlId", "htmlStyle", "htmlData", "includegraphics",
}

_RAW_LATEX_OUTSIDE_MATH_RE = re.compile(
    r"\\(?:times|le|leq|ge|geq|ne|neq|dots|ldots|cdots|frac|sqrt|sum|prod|binom|pmod|equiv|Rightarrow|rightarrow|iff|in|notin|infty|lfloor|rfloor|lceil|rceil|cdot)\b"
)
_XSS_HTML_RE = re.compile(
    r"<\s*(?:script|iframe|object|embed|svg|style|form|meta|link)\b|on[a-z]+\s*=|javascript\s*:|vbscript\s*:|data\s*:\s*text/html",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Persistent Settings Helpers
# ---------------------------------------------------------------------------
def get_auto_statement_validation_record(db: Session) -> Optional[SystemSetting]:
    try:
        return db.get(SystemSetting, AUTO_STATEMENT_VALIDATION_KEY)
    except Exception:
        return None


def is_auto_statement_validation_enabled(db: Session) -> bool:
    rec = get_auto_statement_validation_record(db)
    if rec is None:
        return False
    return str(rec.value or "").strip().lower() in ("1", "true", "yes", "on")


def set_auto_statement_validation_enabled(
    db: Session,
    enabled: bool,
    updated_by: Optional[int] = None,
) -> SystemSetting:
    rec = db.get(SystemSetting, AUTO_STATEMENT_VALIDATION_KEY)
    val = "true" if enabled else "false"
    now = datetime.utcnow()
    if rec is None:
        rec = SystemSetting(key=AUTO_STATEMENT_VALIDATION_KEY, value=val, updated_at=now, updated_by=updated_by)
        db.add(rec)
    else:
        rec.value = val
        rec.updated_at = now
        rec.updated_by = updated_by
    db.commit()
    db.refresh(rec)
    return rec


def record_statement_last_audit(db: Session, when: Optional[datetime] = None) -> None:
    now = when or datetime.utcnow()
    rec = db.get(SystemSetting, STATEMENT_LAST_AUDIT_AT_KEY)
    if rec is None:
        db.add(SystemSetting(key=STATEMENT_LAST_AUDIT_AT_KEY, value=now.isoformat(), updated_at=now))
    else:
        rec.value = now.isoformat()
        rec.updated_at = now
    db.commit()


def get_statement_last_audit(db: Session) -> Optional[str]:
    rec = db.get(SystemSetting, STATEMENT_LAST_AUDIT_AT_KEY)
    return rec.value if rec and rec.value else None


def compute_content_hash(content: Optional[str]) -> str:
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()


def compute_problem_statement_hash(problem: Problem) -> str:
    payload = json.dumps(
        {
            "renderer_version": RENDERER_CONFIG_VERSION,
            "statement_md": problem.statement_md or "",
            "statement_md_en": getattr(problem, "statement_md_en", None) or "",
            "editorial_md": getattr(problem, "editorial_md", None) or "",
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Block & Inline Markdown AST Tokenizer (No Blind Whole-Doc Regexes)
# ---------------------------------------------------------------------------
def _parse_markdown_blocks(md: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Parse Markdown into structural AST blocks (code_fence, display_math, table, heading, paragraph)
    while recording block-level structural errors (unclosed fences, malformed tables, missing heading space).
    """
    lines = (md or "").replace("\r\n", "\n").split("\n")
    blocks: List[Dict[str, Any]] = []
    issues: List[Dict[str, Any]] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]

        # 1. Fenced code block (``` or ~~~)
        m_fence = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if m_fence:
            fence_ch = m_fence.group(1)[0]
            fence_len = len(m_fence.group(1))
            start_line = i + 1
            buf = [line]
            i += 1
            closed = False
            while i < n:
                buf.append(lines[i])
                if re.match(rf"^\s*{re.escape(fence_ch)}{{{fence_len},}}\s*$", lines[i]):
                    closed = True
                    i += 1
                    break
                i += 1
            if not closed:
                issues.append({
                    "category": "unclosed_code_fence",
                    "severity": "error",
                    "line": start_line,
                    "detail": f"Unclosed fenced code block opened at line {start_line}",
                    "auto_fixable": False,
                })
            blocks.append({"type": "code_fence", "start_line": start_line, "text": "\n".join(buf), "closed": closed})
            continue

        # 2. Multi-line display math block ($$ ... $$)
        if re.match(r"^\s*\$\$\s*$", line):
            start_line = i + 1
            buf = []
            i += 1
            closed = False
            while i < n:
                if re.match(r"^\s*\$\$\s*$", lines[i]):
                    closed = True
                    i += 1
                    break
                buf.append(lines[i])
                i += 1
            if not closed:
                issues.append({
                    "category": "unclosed_math_delimiter",
                    "severity": "error",
                    "line": start_line,
                    "detail": f"Unclosed display math block '$$' opened at line {start_line}",
                    "auto_fixable": False,
                })
            blocks.append({"type": "display_math", "start_line": start_line, "value": "\n".join(buf), "closed": closed})
            continue

        # 3. GFM Table block (line with pipes followed by separator row | --- |)
        if "|" in line and i + 1 < n and re.match(r"^\s*\|?\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)+\|?\s*$", lines[i + 1]):
            start_line = i + 1
            table_lines = [line, lines[i + 1]]
            i += 2
            while i < n and lines[i].strip() and ("|" in lines[i] or re.match(r"^\s*[^#|>\-*]", lines[i])):
                # Stop if next line looks like a blank line, heading, or list item
                if not lines[i].strip() or re.match(r"^\s*(?:#{1,6}\s|[-*+]\s|\d+\.\s|```|~~~)", lines[i]):
                    break
                # Stop if line has no pipe and previous line already ended cleanly with |
                if "|" not in lines[i] and table_lines[-1].rstrip().endswith("|"):
                    break
                table_lines.append(lines[i])
                i += 1
            blocks.append({"type": "table", "start_line": start_line, "lines": table_lines})
            continue

        # 4. Heading
        m_head = re.match(r"^(#{1,6})(\s*)(.*)$", line)
        if m_head and not line.startswith("#include"):
            hashes, space, rest = m_head.group(1), m_head.group(2), m_head.group(3)
            if rest and not space:
                issues.append({
                    "category": "heading_format",
                    "severity": "warning",
                    "line": i + 1,
                    "detail": f"Missing space after heading markers '{hashes}' at line {i + 1}",
                    "auto_fixable": True,
                })
            blocks.append({"type": "heading", "start_line": i + 1, "level": len(hashes), "text": line})
            i += 1
            continue

        # 5. Prose / list / paragraph line
        blocks.append({"type": "prose", "start_line": i + 1, "text": line})
        i += 1

    return blocks, issues


def _split_gfm_table_cells(row: str) -> List[str]:
    """Split a GFM table row into cells respecting escaped `\\|` and inline code spans."""
    s = row.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith(r"\|"):
        s = s[:-1]
    cells: List[str] = []
    cur: List[str] = []
    in_code = False
    idx = 0
    while idx < len(s):
        ch = s[idx]
        if ch == "`":
            in_code = not in_code
            cur.append(ch)
        elif ch == "\\" and idx + 1 < len(s) and s[idx + 1] == "|":
            cur.append(r"\|")
            idx += 1
        elif ch == "|" and not in_code:
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        idx += 1
    cells.append("".join(cur).strip())
    return cells


def _tokenize_inline(text: str, line_no: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Tokenize a non-code-fence prose/cell string into inline AST tokens:
    code_span, display_math, inline_math, image, link, text.
    Strictly preserves escaped `\\$`, inline code spans, and URLs.
    """
    tokens: List[Dict[str, Any]] = []
    issues: List[Dict[str, Any]] = []
    n = len(text)
    i = 0
    text_buf: List[str] = []

    def flush_text():
        if text_buf:
            tokens.append({"type": "text", "value": "".join(text_buf), "line": line_no})
            text_buf.clear()

    while i < n:
        ch = text[i]

        # Escaped character outside math/code (e.g. \$, \*, \\)
        if ch == "\\" and i + 1 < n and text[i + 1] == "$":
            text_buf.append(r"\$")
            i += 2
            continue

        # Inline code span (`...` or ``...``)
        if ch == "`":
            ticks = 1
            while i + ticks < n and text[i + ticks] == "`":
                ticks += 1
            delim = "`" * ticks
            end = text.find(delim, i + ticks)
            if end != -1:
                flush_text()
                tokens.append({"type": "code_span", "value": text[i : end + ticks], "line": line_no})
                i = end + ticks
                continue
            text_buf.append(delim)
            i += ticks
            continue

        # Image ![alt](url)
        if ch == "!" and i + 1 < n and text[i + 1] == "[":
            m_img = re.match(r"!\[([^\]]*)\]\(([^)]*)\)", text[i:])
            if m_img:
                flush_text()
                tokens.append({"type": "image", "alt": m_img.group(1), "url": m_img.group(2).strip(), "line": line_no})
                i += m_img.end()
                continue

        # Link [label](url)
        if ch == "[":
            m_lnk = re.match(r"\[([^\]]+)\]\(([^)]*)\)", text[i:])
            if m_lnk:
                flush_text()
                tokens.append({"type": "link", "label": m_lnk.group(1), "url": m_lnk.group(2).strip(), "line": line_no})
                i += m_lnk.end()
                continue

        # Display math $$...$$ on a single line
        if ch == "$" and i + 1 < n and text[i + 1] == "$":
            end = text.find("$$", i + 2)
            if end != -1:
                flush_text()
                tokens.append({"type": "display_math", "value": text[i + 2 : end], "line": line_no})
                i = end + 2
                continue
            flush_text()
            issues.append({
                "category": "unclosed_math_delimiter",
                "severity": "error",
                "line": line_no,
                "detail": f"Unclosed '$$' delimiter at line {line_no}",
                "auto_fixable": False,
            })
            text_buf.append("$$")
            i += 2
            continue

        # Inline math $...$ (respecting escaped \$ inside math)
        if ch == "$":
            # Look for closing unescaped $
            j = i + 1
            found_end = -1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "$":
                    # Avoid empty $$ handled above
                    if j > i + 1:
                        found_end = j
                    break
                j += 1
            if found_end != -1:
                flush_text()
                tokens.append({"type": "inline_math", "value": text[i + 1 : found_end], "line": line_no})
                i = found_end + 1
                continue
            else:
                flush_text()
                issues.append({
                    "category": "unbalanced_dollar",
                    "severity": "error",
                    "line": line_no,
                    "detail": f"Unbalanced '$' delimiter at line {line_no}: {text[max(0, i-20):min(n, i+40)]!r}",
                    "auto_fixable": False,
                })
                text_buf.append("$")
                i += 1
                continue

        text_buf.append(ch)
        i += 1

    flush_text()
    return tokens, issues


# ---------------------------------------------------------------------------
# Per-Expression LaTeX AST Validator (KaTeX Grammar)
# ---------------------------------------------------------------------------
def validate_latex_expression(expr: str, *, display_mode: bool = False, line_no: int = 1) -> List[Dict[str, Any]]:
    """Validate a single LaTeX expression independently against KaTeX rules."""
    issues: List[Dict[str, Any]] = []
    if not expr or not expr.strip():
        issues.append({
            "category": "empty_math",
            "severity": "warning",
            "line": line_no,
            "detail": f"Empty math expression at line {line_no}",
            "auto_fixable": False,
        })
        return issues

    # 1. Unescaped $ inside math mode
    if re.search(r"(?<!\\)\$", expr):
        issues.append({
            "category": "nested_dollar_in_math",
            "severity": "error",
            "line": line_no,
            "detail": f"Nested '$' inside math mode at line {line_no}: {expr[:100]!r}",
            "auto_fixable": True,
        })

    # 2. Markdown bold/italic markers wrongly inside math
    if "**" in expr:
        issues.append({
            "category": "markdown_inside_math",
            "severity": "warning",
            "line": line_no,
            "detail": f"Markdown '**' inside math expression at line {line_no}: {expr[:100]!r}",
            "auto_fixable": False,
        })

    # 3. Walk LaTeX tokens: braces, environments, \left/\right, commands, double-escaping
    brace_depth = 0
    left_depth = 0
    env_stack: List[str] = []
    in_text_arg_depth: Optional[int] = None
    i = 0
    n = len(expr)

    while i < n:
        ch = expr[i]
        if ch == "\\":
            # Row break \\
            if i + 1 < n and expr[i + 1] == "\\":
                # Check double-escaped command like \\le, \\times outside row-break environments
                m_dbl = re.match(r"\\\\([a-zA-Z]+)", expr[i:])
                if m_dbl and m_dbl.group(1) in KATEX_COMMANDS and not env_stack:
                    issues.append({
                        "category": "double_escaped_latex",
                        "severity": "error",
                        "line": line_no,
                        "detail": f"Duplicated backslash '\\\\{m_dbl.group(1)}' in math at line {line_no}",
                        "auto_fixable": True,
                    })
                i += 2
                continue
            # Single-char escaped symbol (\{, \}, \$, \%, \_, \&, \#, \|, \,, \;, \:, \!, \ )
            if i + 1 < n and not expr[i + 1].isalpha():
                i += 2
                continue
            # Named command \cmd
            m_cmd = re.match(r"\\([a-zA-Z]+)", expr[i:])
            if m_cmd:
                cmd = m_cmd.group(1)
                i += len(cmd) + 1
                if cmd in FORBIDDEN_LATEX_COMMANDS:
                    issues.append({
                        "category": "unsupported_latex_command",
                        "severity": "error",
                        "line": line_no,
                        "detail": f"Forbidden/unsupported LaTeX command '\\{cmd}' at line {line_no}",
                        "auto_fixable": False,
                    })
                    continue
                if cmd == "left":
                    left_depth += 1
                    continue
                if cmd == "right":
                    left_depth -= 1
                    if left_depth < 0:
                        issues.append({
                            "category": "unbalanced_latex_delimiter",
                            "severity": "error",
                            "line": line_no,
                            "detail": f"Unmatched '\\right' without '\\left' at line {line_no}",
                            "auto_fixable": False,
                        })
                        left_depth = 0
                    continue
                if cmd in ("begin", "end"):
                    m_env = re.match(r"\s*\{([^}]+)\}", expr[i:])
                    if not m_env:
                        issues.append({
                            "category": "malformed_latex_environment",
                            "severity": "error",
                            "line": line_no,
                            "detail": f"Missing environment name after '\\{cmd}' at line {line_no}",
                            "auto_fixable": False,
                        })
                        continue
                    env_name = m_env.group(1).strip()
                    i += m_env.end()
                    if env_name not in KATEX_ENVIRONMENTS:
                        issues.append({
                            "category": "unsupported_latex_environment",
                            "severity": "error",
                            "line": line_no,
                            "detail": f"Unsupported KaTeX environment '{env_name}' at line {line_no}",
                            "auto_fixable": False,
                        })
                    if cmd == "begin":
                        env_stack.append(env_name)
                    else:
                        if not env_stack or env_stack[-1] != env_name:
                            issues.append({
                                "category": "unbalanced_latex_environment",
                                "severity": "error",
                                "line": line_no,
                                "detail": f"Mismatched '\\end{{{env_name}}}' at line {line_no}",
                                "auto_fixable": False,
                            })
                        else:
                            env_stack.pop()
                    continue
                if cmd in ("text", "textrm", "textbf", "textit", "texttt", "mbox", "hbox"):
                    if i < n and expr[i] == "{":
                        in_text_arg_depth = brace_depth + 1
                    continue
                if cmd not in KATEX_COMMANDS:
                    issues.append({
                        "category": "unsupported_latex_command",
                        "severity": "error",
                        "line": line_no,
                        "detail": f"Unsupported/unknown LaTeX command '\\{cmd}' at line {line_no}",
                        "auto_fixable": False,
                    })
                continue
        elif ch == "{":
            brace_depth += 1
        elif ch == "}":
            if in_text_arg_depth is not None and brace_depth == in_text_arg_depth:
                in_text_arg_depth = None
            brace_depth -= 1
            if brace_depth < 0:
                issues.append({
                    "category": "unclosed_latex_brace",
                    "severity": "error",
                    "line": line_no,
                    "detail": f"Unexpected closing '}}' in math at line {line_no}",
                    "auto_fixable": False,
                })
                brace_depth = 0
        i += 1

    if brace_depth != 0:
        issues.append({
            "category": "unclosed_latex_brace",
            "severity": "error",
            "line": line_no,
            "detail": f"Unclosed '{{' brace ({brace_depth} open) in math at line {line_no}: {expr[:100]!r}",
            "auto_fixable": False,
        })
    if left_depth != 0:
        issues.append({
            "category": "unbalanced_latex_delimiter",
            "severity": "error",
            "line": line_no,
            "detail": f"Unclosed '\\left' without matching '\\right' at line {line_no}",
            "auto_fixable": False,
        })
    if env_stack:
        issues.append({
            "category": "unbalanced_latex_environment",
            "severity": "error",
            "line": line_no,
            "detail": f"Unclosed LaTeX environment(s) {env_stack} at line {line_no}",
            "auto_fixable": False,
        })

    return issues


# ---------------------------------------------------------------------------
# Full AST Statement Validator
# ---------------------------------------------------------------------------
def validate_statement_ast(md: str, *, lang: str = "vi") -> Dict[str, Any]:
    """Validate a Markdown+LaTeX statement via block & inline AST + per-expression LaTeX validation."""
    if not md or not md.strip():
        return {"valid": True, "issues": [], "categories": [], "math_expressions": 0}

    blocks, issues = _parse_markdown_blocks(md)
    math_count = 0

    def _validate_inline_string(s: str, line_no: int, *, in_table: bool = False):
        nonlocal math_count
        # Check XSS / dangerous HTML outside code blocks
        no_inline_code = re.sub(r"`[^`\n]+`", "", s)
        if _XSS_HTML_RE.search(no_inline_code):
            issues.append({
                "category": "xss_or_unsafe_html",
                "severity": "fatal",
                "line": line_no,
                "detail": f"Unsafe HTML or script URL detected at line {line_no}",
                "auto_fixable": False,
            })

        # Check ASCII control-character corruption from unescaped JSON LaTeX (\times, \to, \frac, \begin, \neq)
        if re.search(r"\t(?:imes|ext\b|au\b|heta\b)|\x0c(?:rac|orall)\b|\x08(?:egin|inom)\b", no_inline_code):
            issues.append({
                "category": "json_control_char_corruption",
                "severity": "error",
                "line": line_no,
                "detail": f"JSON control character corrupted LaTeX command (e.g. \\times/\\frac/\\begin) at line {line_no}",
                "auto_fixable": True,
            })

        # Literal escaped newlines outside code spans
        if re.search(rf"\\n(?!{_LATEX_N_CMD_LOOKAHEAD})", no_inline_code):
            issues.append({
                "category": "literal_escaped_newline",
                "severity": "error",
                "line": line_no,
                "detail": f"Literal escaped '\\n' sequence in rendered text at line {line_no}",
                "auto_fixable": True,
            })

        tokens, inline_issues = _tokenize_inline(s, line_no)
        issues.extend(inline_issues)
        for tok in tokens:
            ttype = tok["type"]
            if ttype in ("inline_math", "display_math"):
                math_count += 1
                issues.extend(
                    validate_latex_expression(tok["value"], display_mode=(ttype == "display_math"), line_no=line_no)
                )
            elif ttype == "text":
                val = tok["value"]
                if _RAW_LATEX_OUTSIDE_MATH_RE.search(val):
                    issues.append({
                        "category": "raw_latex_outside_math",
                        "severity": "error",
                        "line": line_no,
                        "detail": f"Raw LaTeX command in plain text at line {line_no}: {val[:100]!r}",
                        "auto_fixable": True,
                    })
                if re.search(r"&(?:nbsp|lt|gt|amp|le|ge|times|minus|ndash|mdash);", val):
                    issues.append({
                        "category": "html_entity",
                        "severity": "warning",
                        "line": line_no,
                        "detail": f"HTML entity found in prose at line {line_no}",
                        "auto_fixable": False,
                    })
                if re.search(rf"[{_SUP_CHARS}{_SUB_CHARS}]", val):
                    issues.append({
                        "category": "unicode_math_scripts",
                        "severity": "warning",
                        "line": line_no,
                        "detail": f"Unicode super/subscript outside LaTeX at line {line_no}: {val[:100]!r}",
                        "auto_fixable": True,
                    })
            elif ttype == "image":
                url = tok["url"]
                if not url or not re.match(r"^(?:https?://|/|data:image/)", url, re.IGNORECASE):
                    issues.append({
                        "category": "broken_image_ref",
                        "severity": "error",
                        "line": line_no,
                        "detail": f"Invalid or unsafe image URL {url!r} at line {line_no}",
                        "auto_fixable": False,
                    })
            elif ttype == "link":
                url = tok["url"]
                if re.match(r"^\s*(?:javascript|vbscript|data)\s*:", url, re.IGNORECASE):
                    issues.append({
                        "category": "xss_or_unsafe_html",
                        "severity": "fatal",
                        "line": line_no,
                        "detail": f"Unsafe link URL scheme at line {line_no}",
                        "auto_fixable": False,
                    })

    for blk in blocks:
        btype = blk["type"]
        if btype == "code_fence":
            continue
        if btype == "display_math":
            math_count += 1
            issues.extend(validate_latex_expression(blk["value"], display_mode=True, line_no=blk["start_line"]))
            continue
        if btype == "table":
            tlines = blk["lines"]
            header_cols = len(_split_gfm_table_cells(tlines[0]))
            for offset, row in enumerate(tlines):
                line_no = blk["start_line"] + offset
                if offset == 1:
                    continue
                cells = _split_gfm_table_cells(row)
                if len(cells) != header_cols:
                    # Check if unescaped | inside $...$ caused the column split!
                    has_pipe_in_math = bool(re.search(r"\$[^$\n]*\|[^$\n]*\$", row))
                    issues.append({
                        "category": "table_pipe_in_math" if has_pipe_in_math else "malformed_table",
                        "severity": "error",
                        "line": line_no,
                        "detail": (
                            f"Unescaped '|' inside math splits Markdown table row at line {line_no} ({len(cells)} vs {header_cols} cols)"
                            if has_pipe_in_math
                            else f"Malformed Markdown table row at line {line_no} ({len(cells)} vs {header_cols} cols)"
                        ),
                        "auto_fixable": True,
                    })
                for cell in cells:
                    _validate_inline_string(cell, line_no, in_table=True)
            continue
        if btype == "heading":
            if lang == "en" and re.match(r"^#{1,4}\s*Bài\s+\d+\s*[:.\-]", blk["text"], re.IGNORECASE):
                issues.append({
                    "category": "vn_heading_in_en",
                    "severity": "warning",
                    "line": blk["start_line"],
                    "detail": f"Vietnamese 'Bài N' heading in English statement at line {blk['start_line']}",
                    "auto_fixable": True,
                })
            _validate_inline_string(blk["text"], blk["start_line"])
            continue
        if btype == "prose":
            _validate_inline_string(blk["text"], blk["start_line"])

    cats = sorted({x["category"] for x in issues})
    has_errors = any(x["severity"] in ("error", "fatal") for x in issues)
    return {
        "valid": not has_errors and len(issues) == 0,
        "has_errors": has_errors,
        "issues": issues,
        "categories": cats,
        "math_expressions": math_count,
    }


# ---------------------------------------------------------------------------
# Safe, Deterministic, Idempotent AST Normalizer
# ---------------------------------------------------------------------------
def _replace_unicode_scripts(s: str) -> str:
    s = re.sub(
        rf"([A-Za-z0-9\)\}}])([{_SUP_CHARS}]+)",
        lambda m: f"{m.group(1)}^{{{m.group(2).translate(_UNICODE_SUP)}}}",
        s,
    )
    s = re.sub(
        rf"([A-Za-z])([{_SUB_CHARS}]+)",
        lambda m: f"{m.group(1)}_{{{m.group(2).translate(_UNICODE_SUB)}}}",
        s,
    )
    return s


def _escape_table_math_pipes(line: str) -> str:
    """Inside a Markdown table row, replace raw `|` inside `$...$` math spans with `\\vert `
    so remark-gfm does not split table cells while KaTeX renders identical vertical bars.
    Strictly preserves inline code spans and escaped `\\$`.
    """
    out: List[str] = []
    n = len(line)
    i = 0
    while i < n:
        ch = line[i]
        if ch == "`":
            end = line.find("`", i + 1)
            if end != -1:
                out.append(line[i : end + 1])
                i = end + 1
                continue
        if ch == "\\" and i + 1 < n:
            out.append(line[i : i + 2])
            i += 2
            continue
        if ch == "$" and not (i + 1 < n and line[i + 1] == "$"):
            # Scan to matching unescaped $ on the same table row (allowing | inside!)
            j = i + 1
            found = -1
            while j < n:
                if line[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if line[j] == "$":
                    found = j
                    break
                j += 1
            if found != -1:
                inner = line[i + 1 : found]
                if "|" in inner:
                    # Replace unescaped | with \vert (clean spacing so \vert x doesn't glue to letters)
                    inner = re.sub(r"(?<!\\)\|", r"\\vert ", inner)
                    inner = re.sub(r"\\vert\s+([=<>+\-,\.\)\];])", r"\\vert \1", inner)
                    inner = re.sub(r"\\vert\s+$", r"\\vert", inner)
                out.append(f"${inner}$")
                i = found + 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _repair_broken_multiline_tables(text: str) -> str:
    """Repair unambiguous multi-line sample table rows where a cell broke across raw newlines
    instead of `<br>` (e.g. `#22 NGUYENTO`, `#24 XANHAT`).
    """
    lines = text.split("\n")
    out: List[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        # Detect GFM table header + separator
        if "|" in line and i + 1 < n and re.match(r"^\s*\|?\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)+\|?\s*$", lines[i + 1]):
            header_cols = len(_split_gfm_table_cells(line))
            out.append(line)
            out.append(lines[i + 1])
            i += 2
            while i < n:
                cur = lines[i]
                if not cur.strip() or re.match(r"^\s*(?:#{1,6}\s|[-*+]\s|```|~~~)", cur):
                    break
                cur_stripped = cur.strip()
                # If row starts with `|` but has fewer columns than header and doesn't end with `|`,
                # join continuation lines with `<br>` until column count matches header_cols!
                if cur_stripped.startswith("|") and not cur_stripped.endswith("|") and len(_split_gfm_table_cells(cur)) < header_cols:
                    merged = cur_stripped
                    j = i + 1
                    while j < n and lines[j].strip() and not re.match(r"^\s*(?:#{1,6}\s|[-*+]\s|```|~~~)", lines[j]):
                        nxt = lines[j].strip()
                        merged = f"{merged}<br>{nxt}"
                        j += 1
                        if merged.endswith("|") and len(_split_gfm_table_cells(merged)) >= header_cols:
                            break
                    out.append(_escape_table_math_pipes(merged))
                    i = j
                    continue
                out.append(_escape_table_math_pipes(cur))
                i += 1
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def _repair_math_spans_scanner(text: str) -> str:
    """Line-by-line paired `$...$` scanner that repairs nested `$` around `\\times` and
    trailing math fragments (`\\times 10⁵`, `\\le 10⁵`, Unicode scripts) strictly on real
    opening/closing math spans so prose between two separate `$...$` spans is NEVER merged.
    """
    case_a1 = re.compile(r"^([A-Za-z0-9]+\s*\\times\s*[A-Za-z0-9]+)\$(\^\{?\d+\}?[^$\n]*)\$")
    case_a2 = re.compile(r"^([A-Za-z0-9]+\s*\\times\s*[A-Za-z0-9]+)\$(\s*(?:\\times|=|\+|-)[^$\n]*)\$")
    inner_end_op1 = re.compile(r"(?:\\le|\\ge|<=|>=|=|<|>|\+|-)\s*$")
    inner_end_op2 = re.compile(r"[=+\-]\s*$")
    trail_times = re.compile(rf"^\s*(\\times\s*10(?:\^\{{?\d+\}}?|[{_SUP_CHARS}]+))")
    trail_ineq = re.compile(
        rf"^\s*((?:\\le\b|\\ge\b|<=|>=)\s*[−\-]?(?:10(?:\^\{{?\d+\}}?|[{_SUP_CHARS}]+)|\d+|[A-Za-z](?:_\{{\w+\}}|_\w|[{_SUB_CHARS}]+)?))"
    )
    trail_scripts = re.compile(
        rf"^((?:[{_SUP_CHARS}]+|[{_SUB_CHARS}]+)(?:\s*(?:\\le\b|\\ge\b|<=|>=|<|>|=)\s*[^\s;,\.\)\n]+)*)"
    )
    trail_sub_ineq = re.compile(
        rf"^\s*([{_SUB_CHARS}]+\s*(?:\\le\b|\\ge\b|<=|>=|<|>|=)\s*(?:10(?:[{_SUP_CHARS}]+|\^\{{?\d+\}}?)|\d+|[A-Za-z]))"
    )

    out_lines: List[str] = []
    for line in text.split("\n"):
        n = len(line)
        i = 0
        buf: List[str] = []
        while i < n:
            ch = line[i]
            if ch == "\\" and i + 1 < n:
                buf.append(line[i : i + 2])
                i += 2
                continue
            if ch == "$" and i + 1 < n and line[i + 1] == "$":
                # Keep display math $$...$$ untouched
                end = line.find("$$", i + 2)
                if end != -1:
                    buf.append(line[i : end + 2])
                    i = end + 2
                else:
                    buf.append("$$")
                    i += 2
                continue
            if ch == "$":
                # Find matching unescaped closing `$` on this line
                j = i + 1
                close = -1
                while j < n:
                    if line[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if line[j] == "$":
                        close = j
                        break
                    j += 1
                if close == -1:
                    buf.append(ch)
                    i += 1
                    continue
                inner = line[i + 1 : close]
                pos = close + 1
                # Case A: nested `$` around `\times`
                if inner_end_op1.search(inner):
                    m = case_a1.match(line[pos:])
                    if m:
                        inner = inner + m.group(1) + m.group(2)
                        pos += m.end()
                if inner_end_op2.search(inner):
                    m = case_a2.match(line[pos:])
                    if m:
                        inner = inner + m.group(1) + m.group(2)
                        pos += m.end()
                # Case B: trailing math fragments directly after closing `$`
                for _ in range(4):
                    rest = line[pos:]
                    if not rest:
                        break
                    m1 = trail_times.match(rest)
                    if m1:
                        inner = f"{inner} {_replace_unicode_scripts(m1.group(1))}"
                        pos += m1.end()
                        continue
                    m2 = trail_ineq.match(rest)
                    if m2:
                        inner = f"{inner} {_replace_unicode_scripts(m2.group(1).replace('−', '-'))}"
                        pos += m2.end()
                        continue
                    m3 = trail_scripts.match(rest)
                    if m3:
                        inner = f"{inner}{_replace_unicode_scripts(m3.group(1))}"
                        pos += m3.end()
                        continue
                    m4 = trail_sub_ineq.match(rest)
                    if m4:
                        inner = f"{inner}{_replace_unicode_scripts(m4.group(1))}"
                        pos += m4.end()
                        continue
                    break
                buf.append(f"${inner}$")
                i = pos
                continue
            buf.append(ch)
            i += 1
        out_lines.append("".join(buf))
    return "\n".join(out_lines)


def _normalize_prose_chunk(text: str, *, lang: str = "vi") -> str:
    s = text

    # 0. Repair JSON/string-literal ASCII control-character LaTeX corruptions
    #    (\t+imes -> \times, \t+o -> \to inside math, \f+rac -> \frac, \b+egin -> \begin, $u \n eq v$ -> $u \neq v$)
    s = re.sub(r"\t(imes)", r"\\t\1", s)
    s = re.sub(r"\t(ext|au|heta|riangle|ilde)\b", r"\\t\1", s)
    s = re.sub(r"\x0c(rac|orall)\b", r"\\f\1", s)
    s = re.sub(r"\x08(egin|inom|ig|igl|igr|ar|oldsymbol|oxed)\b", r"\\b\1", s)
    s = re.sub(r"\r(ight|Vert|vert|angle|ceil|floor)\b", r"\\r\1", s)
    s = re.sub(r"(\$[A-Za-z0-9_{}\(\)\s]{1,24})\neq\b([^$\n]{1,24}\$)", r"\1\\neq\2", s)
    # Repair `$|$x_i - x_j$| + |$y_i - y_j$|$` nested absolute-value `$` corruption
    s = re.sub(r"\$\|\$([^$\n|]+)\$\|\s*([+\-])\s*\|\$([^$\n|]+)\$\|\$", r"$|\1| \2 |\3|$", s)

    # 1. Unescape literal escaped newlines without touching LaTeX \neq/\ne/\nu/\nabla/\ni/\not/\notin...
    lit_nl_re = re.compile(rf"\\n(?!{_LATEX_N_CMD_LOOKAHEAD})")
    for _ in range(3):
        nxt = s.replace("\\r\\n", "\n")
        nxt = lit_nl_re.sub("\n", nxt)
        if nxt == s:
            break
        s = nxt

    # 2. Fix missing space after ATX headings (e.g. `###Bài 1` -> `### Bài 1`, excluding `#include`)
    s = re.sub(r"(?m)^(#{1,6})(?!#|\s|include\b)(\S)", r"\1 \2", s)

    # 3. Repair `$($...$)$` nested paren-math corruption
    s = re.sub(r"\$\(\$([^$\n]+?)\$\)\$", r"$(\1)$", s)

    # 4. Repair nested `$` around `\times` and trailing inequalities/Unicode scripts via exact span scanner
    s = _repair_math_spans_scanner(s)

    # 5. Clean existing inline `$...$` spans: double-escaped commands (outside envs), Unicode scripts, minus sign
    def _clean_inline_math(m: re.Match) -> str:
        inner = m.group(1)
        inner = re.sub(r"\t(o)\b", r"\\t\1", inner)
        if r"\begin{" not in inner:
            inner = re.sub(
                r"\\\\(le|leq|ge|geq|ne|neq|times|dots|ldots|cdots|frac|sqrt|sum|prod|binom|pmod|text|in|notin|infty|cdot|vert|lvert|rvert)\b",
                r"\\\1",
                inner,
            )
        inner = inner.replace("−", "-").replace("×", r"\times ")
        inner = _replace_unicode_scripts(inner)
        inner = re.sub(r"10\^(\d+)", r"10^{\1}", inner)
        return f"${inner}$"

    s = re.sub(r"(?<!\$)(?<!\\)\$(?!\$)([^$\n]+?)(?<!\\)\$(?!\$)", _clean_inline_math, s)

    # 6. Wrap remaining unwrapped LaTeX commands outside existing math spans
    math_split = re.compile(r"(\$\$[\s\S]*?\$\$|(?<!\\)\$[^$\n]+?(?<!\\)\$)")
    parts = math_split.split(s)
    rebuilt: List[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            rebuilt.append(part)
            continue
        p = part

        def _wrap_raw_paren(m: re.Match) -> str:
            inner = m.group(1)
            if not re.search(r"\\(?:le|ge|ne|times|dots|cdot|to)\b", inner):
                return m.group(0)
            clauses = []
            for c in inner.split(";"):
                c = c.strip()
                if not c:
                    continue
                c = c.replace("−", "-").replace("×", r"\times ")
                c = _replace_unicode_scripts(c)
                c = re.sub(r"10\^(\d+)", r"10^{\1}", c)
                clauses.append(f"${c}$")
            return "(" + "; ".join(clauses) + ")"

        p = re.sub(r"\(([^()\n$]*?\\(?:le|ge|ne|times|dots|cdot|to)\b[^()\n$]*?)\)", _wrap_raw_paren, p)
        # Re-split so math spans newly wrapped by `_wrap_raw_paren` are NEVER double-wrapped into `$$...$$`
        sub_parts = math_split.split(p)
        for s_idx in range(0, len(sub_parts), 2):
            sp = sub_parts[s_idx]
            if not sp:
                continue
            sp = re.sub(
                rf"((?:\d+|[A-Za-z](?:_\{{\w+\}}|_\w|[{_SUB_CHARS}]+)?)\s*(?:\\times\s*(?:10(?:\^\{{?\d+\}}?|[{_SUP_CHARS}]+)|\d+|[A-Za-z](?:_\{{\w+\}}|_\w|[{_SUB_CHARS}]+)?))+)",
                lambda m: f"${_replace_unicode_scripts(m.group(1).strip())}$",
                sp,
            )
            sp = re.sub(
                rf"([−\-]?(?:10(?:\^\{{?\d+\}}?|[{_SUP_CHARS}]+)|\d+|[A-Za-z](?:_\{{\w+\}}|_\w|[{_SUB_CHARS}]+)?)(?:\s*\\(?:le|ge|ne)\s*[−\-]?(?:10(?:\^\{{?\d+\}}?|[{_SUP_CHARS}]+)|\d+|[A-Za-z](?:_\{{\w+\}}|_\w|[{_SUB_CHARS}]+)?))+)",
                lambda m: f"${_replace_unicode_scripts(m.group(1).replace('−', '-').strip())}$",
                sp,
            )
            sp = re.sub(r"\\dots\b", r"$\\dots$", sp)
            sub_parts[s_idx] = sp
        rebuilt.append("".join(sub_parts))
    s = "".join(rebuilt)

    # 7. In English mode, replace leading Vietnamese `### Bài N:` with `### Problem N:`
    if lang == "en":
        s = re.sub(r"^(#{1,4}\s*)Bài\s+(\d+)\s*([:.\-])", r"\1Problem \2\3", s, flags=re.IGNORECASE | re.MULTILINE)

    return s


def normalize_statement_deterministic(md: str, *, lang: str = "vi") -> str:
    """AST-respecting deterministic formatter that strictly preserves fenced & inline code blocks."""
    if not md:
        return md or ""
    # Step A: Split ONLY by fenced code blocks first so GFM tables containing inline code headers (`PAL.INP`) stay intact
    fence_pat = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~)")
    inline_code_pat = re.compile(r"(`[^`\n]+`)")
    out: List[str] = []
    last = 0
    for fm in fence_pat.finditer(md):
        if fm.start() > last:
            chunk = md[last : fm.start()]
            # Apply inline prose normalization outside inline code spans
            parts = inline_code_pat.split(chunk)
            rebuilt = "".join(
                seg if idx % 2 == 1 else _normalize_prose_chunk(seg, lang=lang)
                for idx, seg in enumerate(parts)
            )
            # Repair broken multi-line sample tables & table math pipes across complete non-fenced block
            out.append(_repair_broken_multiline_tables(rebuilt))
        out.append(fm.group(0))
        last = fm.end()
    if last < len(md):
        chunk = md[last:]
        parts = inline_code_pat.split(chunk)
        rebuilt = "".join(
            seg if idx % 2 == 1 else _normalize_prose_chunk(seg, lang=lang)
            for idx, seg in enumerate(parts)
        )
        out.append(_repair_broken_multiline_tables(rebuilt))
    return "".join(out)


def classify_statement_change(old_md: str, new_md: str) -> str:
    """Distinguish `presentation_only` formatting fixes from `semantic_risk` edits.

    Compares extracted code blocks and numeric literals (after normalizing Unicode superscripts
    like 10⁵ -> 10^5) so pure delimiter/escaping/table repairs never trigger test rejudging.
    """
    def _code_blocks(s: str) -> List[str]:
        return re.findall(r"```[\s\S]*?```|`[^`\n]+`", s or "")

    def _numbers(s: str) -> List[str]:
        norm = _replace_unicode_scripts(s or "")
        return re.findall(r"\d+", norm)

    if _code_blocks(old_md) != _code_blocks(new_md):
        return "semantic_risk"
    if _numbers(old_md) != _numbers(new_md):
        return "semantic_risk"
    return "presentation_only"


def build_unified_diff(original: str, proposed: str, *, label: str = "statement_md") -> List[str]:
    return list(
        difflib.unified_diff(
            (original or "").splitlines(),
            (proposed or "").splitlines(),
            fromfile=f"{label} (original)",
            tofile=f"{label} (repaired)",
            lineterm="",
        )
    )


def analyze_statement_content(md: str, *, lang: str = "vi") -> Dict[str, Any]:
    """Run full pipeline: Parse -> Validate -> Safe Normalize -> Re-Verify -> Idempotency -> Classify."""
    raw = md or ""
    before = validate_statement_ast(raw, lang=lang)
    if before["valid"]:
        return {
            "status": "VERIFIED",
            "original_content": raw,
            "proposed_content": raw,
            "changed": False,
            "idempotent": True,
            "change_classification": "presentation_only",
            "issues_before": [],
            "issues_after": [],
            "error_categories": [],
            "diff": [],
        }

    # Fatal XSS/unsafe HTML is immediately INVALID and never auto-repaired blindly
    if any(x["severity"] == "fatal" for x in before["issues"]):
        return {
            "status": "INVALID",
            "original_content": raw,
            "proposed_content": raw,
            "changed": False,
            "idempotent": True,
            "change_classification": "semantic_risk",
            "issues_before": before["issues"],
            "issues_after": before["issues"],
            "error_categories": before["categories"],
            "diff": [],
        }

    repaired = normalize_statement_deterministic(raw, lang=lang)
    repaired_twice = normalize_statement_deterministic(repaired, lang=lang)
    is_idempotent = repaired == repaired_twice
    after = validate_statement_ast(repaired, lang=lang)
    changed = repaired != raw
    change_cls = classify_statement_change(raw, repaired) if changed else "presentation_only"

    if after["valid"] and changed and is_idempotent and change_cls == "presentation_only":
        status = "REPAIRED"
    elif not after["has_errors"] and changed and is_idempotent and change_cls == "presentation_only":
        # Only non-fatal warnings remain (e.g. prose Unicode scripts without raw LaTeX)
        status = "REPAIRED" if not after["issues"] else "NEEDS_REVIEW"
    elif after["has_errors"]:
        # Unresolved syntax/KaTeX errors remain -> NEEDS_REVIEW (or INVALID if broken KaTeX/unclosed fence)
        fatal_cats = {"unclosed_code_fence", "unclosed_math_delimiter", "unclosed_latex_brace", "unbalanced_latex_environment", "unsupported_latex_command"}
        if any(c in fatal_cats for c in after["categories"]):
            status = "INVALID"
        else:
            status = "NEEDS_REVIEW"
    else:
        status = "NEEDS_REVIEW"

    return {
        "status": status,
        "original_content": raw,
        "proposed_content": repaired if changed else raw,
        "changed": changed,
        "idempotent": is_idempotent,
        "change_classification": change_cls,
        "issues_before": before["issues"],
        "issues_after": after["issues"],
        "error_categories": before["categories"],
        "diff": build_unified_diff(raw, repaired) if changed else [],
    }


# ---------------------------------------------------------------------------
# Problem Statement Validation, Auto-Repair, Staging, Rollback & Job Queue
# ---------------------------------------------------------------------------
def validate_problem_statements(
    db: Session,
    problem_id: int,
    *,
    job_id: Optional[int] = None,
    auto_repair: bool = False,
    admin_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Audit `statement_md`, `statement_md_en`, and `editorial_md` of a problem.

    - Applies deterministic `presentation_only` repairs automatically ONLY when
      `auto_repair=True`, problem is NOT in an active/finalized official contest,
      and optimistic `source_content_hash` matches.
    - Stages repairs as `staged_contest` for active/finalized official contests.
    - Never triggers test rejudging for presentation-only formatting repairs.
    """
    t0 = time.perf_counter()
    p = db.get(Problem, problem_id)
    if not p:
        raise ValueError(f"Problem #{problem_id} not found")

    now = datetime.utcnow()
    affected_contests = get_affected_contests(db, p.id)
    in_official_contest = any(c["requires_approval"] for c in affected_contests)

    # Clear prior unapplied findings for this problem so latest scan is authoritative
    old_findings = db.scalars(
        select(StatementIntegrityFinding).where(
            StatementIntegrityFinding.problem_id == p.id,
            StatementIntegrityFinding.repair_state.in_(["none", "proposed", "staged_contest"]),
        )
    ).all()
    for f in old_findings:
        db.delete(f)
    db.flush()

    fields_to_check = [
        ("statement_md", "vi", p.statement_md or ""),
        ("statement_md_en", "en", getattr(p, "statement_md_en", None) or ""),
        ("editorial_md", "vi", getattr(p, "editorial_md", None) or ""),
    ]

    statuses: List[str] = []
    auto_repaired_fields: List[str] = []
    staged_fields: List[str] = []
    issues_total = 0

    for field_name, lang, raw_content in fields_to_check:
        if not raw_content.strip():
            continue
        analysis = analyze_statement_content(raw_content, lang=lang)
        st = analysis["status"]
        issues_total += len(analysis["issues_before"])
        src_hash = compute_content_hash(raw_content)

        if st == "VERIFIED":
            statuses.append("VERIFIED")
            continue

        can_auto = (
            auto_repair
            and not in_official_contest
            and st == "REPAIRED"
            and analysis["changed"]
            and analysis["idempotent"]
            and analysis["change_classification"] == "presentation_only"
        )

        if can_auto:
            # Optimistic concurrency guard: re-check current DB content hasn't changed
            db.refresh(p)
            cur_val = getattr(p, field_name, "") or ""
            if compute_content_hash(cur_val) != src_hash:
                statuses.append("NEEDS_REVIEW")
                continue

            repaired_text = analysis["proposed_content"]
            rev = StatementRepairRevision(
                problem_id=p.id,
                field=field_name,
                original_content=cur_val,
                repaired_content=repaired_text,
                change_classification="presentation_only",
                applied_by=admin_id,
                applied_automatically=True,
                created_at=now,
            )
            db.add(rev)
            if field_name == "statement_md":
                db.add(
                    ProblemRevision(
                        problem_id=p.id,
                        editor_id=admin_id,
                        title=p.title,
                        statement_md=cur_val,
                        subtask_config=p.subtask_config,
                        note="Auto-saved before deterministic formatting repair",
                    )
                )
            setattr(p, field_name, repaired_text)
            finding = StatementIntegrityFinding(
                job_id=job_id,
                problem_id=p.id,
                field=field_name,
                status="REPAIRED",
                error_categories_json=json.dumps(analysis["error_categories"], ensure_ascii=False),
                issues_json=json.dumps(analysis["issues_before"], ensure_ascii=False),
                original_content=cur_val,
                proposed_content=repaired_text,
                source_content_hash=src_hash,
                change_classification="presentation_only",
                repair_state="applied",
                created_at=now,
                updated_at=now,
            )
            db.add(finding)
            auto_repaired_fields.append(field_name)
            statuses.append("REPAIRED")
        else:
            if in_official_contest and analysis["changed"]:
                rstate = "staged_contest"
                staged_fields.append(field_name)
            elif analysis["changed"]:
                rstate = "proposed"
            else:
                rstate = "none"

            finding = StatementIntegrityFinding(
                job_id=job_id,
                problem_id=p.id,
                field=field_name,
                status=st,
                error_categories_json=json.dumps(analysis["error_categories"], ensure_ascii=False),
                issues_json=json.dumps(analysis["issues_before"], ensure_ascii=False),
                original_content=raw_content,
                proposed_content=analysis["proposed_content"] if analysis["changed"] else None,
                source_content_hash=src_hash,
                change_classification=analysis["change_classification"],
                repair_state=rstate,
                created_at=now,
                updated_at=now,
            )
            db.add(finding)
            statuses.append(st)

    # Aggregate overall problem statement status
    if "INVALID" in statuses:
        overall = "INVALID"
    elif "NEEDS_REVIEW" in statuses:
        overall = "NEEDS_REVIEW"
    elif "REPAIRED" in statuses:
        overall = "REPAIRED"
    else:
        overall = "VERIFIED"

    p.statement_integrity_status = overall
    p.statement_last_validated_at = now
    p.statement_integrity_hash = compute_problem_statement_hash(p)
    db.commit()

    record_statement_last_audit(db, now)
    return {
        "problem_id": p.id,
        "problem_code": p.code,
        "status": overall,
        "issues_found": issues_total,
        "auto_repaired_fields": auto_repaired_fields,
        "staged_contest_fields": staged_fields,
        "in_official_contest": in_official_contest,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
    }


def apply_statement_repairs(
    db: Session,
    problem_id: int,
    *,
    finding_ids: Optional[List[int]] = None,
    approve_contest_changes: bool = False,
    approve_semantic_changes: bool = False,
    admin_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Transactionally apply proposed/staged statement repairs with concurrent-edit protection."""
    p = db.get(Problem, problem_id)
    if not p:
        raise ValueError(f"Problem #{problem_id} not found")

    in_official_contest = has_official_active_or_finalized_contest(db, p.id)
    if in_official_contest and not approve_contest_changes:
        raise PermissionError(
            "Problem belongs to an active or finalized official contest. Explicit admin approval (approve_contest_changes=true) is required."
        )

    stmt = select(StatementIntegrityFinding).where(
        StatementIntegrityFinding.problem_id == p.id,
        StatementIntegrityFinding.repair_state.in_(["proposed", "staged_contest"]),
    )
    if finding_ids is not None:
        stmt = stmt.where(StatementIntegrityFinding.id.in_(finding_ids))
    findings = list(db.scalars(stmt.order_by(StatementIntegrityFinding.id.asc())).all())

    now = datetime.utcnow()
    revision_ids: List[int] = []
    skipped_stale: List[int] = []
    triggered_test_revalidation = False

    for f in findings:
        if not f.proposed_content or f.field not in ("statement_md", "statement_md_en", "editorial_md"):
            continue
        if f.change_classification == "semantic_risk" and not approve_semantic_changes:
            raise PermissionError(
                f"Finding #{f.id} ({f.field}) may affect problem semantics. Explicit approval (approve_semantic_changes=true) is required."
            )

        current_val = getattr(p, f.field, "") or ""
        if f.source_content_hash and compute_content_hash(current_val) != f.source_content_hash:
            # Concurrent edit protection: do not overwrite newer admin edits!
            skipped_stale.append(f.id)
            continue

        rev = StatementRepairRevision(
            problem_id=p.id,
            finding_id=f.id,
            field=f.field,
            original_content=current_val,
            repaired_content=f.proposed_content,
            change_classification=f.change_classification,
            applied_by=admin_id,
            applied_automatically=False,
            created_at=now,
        )
        db.add(rev)
        db.flush()
        if f.field == "statement_md":
            db.add(
                ProblemRevision(
                    problem_id=p.id,
                    editor_id=admin_id,
                    title=p.title,
                    statement_md=current_val,
                    subtask_config=p.subtask_config,
                    note=f"Saved before Statement Integrity repair #{rev.id}",
                )
            )
        setattr(p, f.field, f.proposed_content)
        f.repair_state = "applied"
        f.status = "REPAIRED"
        f.updated_at = now
        revision_ids.append(rev.id)

        # Only trigger Test Case Integrity revalidation if repair was classified semantic_risk!
        if f.change_classification == "semantic_risk":
            triggered_test_revalidation = True

    if revision_ids:
        # Re-evaluate overall status cleanly without re-creating findings
        rem_open = db.scalars(
            select(StatementIntegrityFinding).where(
                StatementIntegrityFinding.problem_id == p.id,
                StatementIntegrityFinding.repair_state.in_(["none", "proposed", "staged_contest"]),
            )
        ).all()
        if any(x.status == "INVALID" for x in rem_open):
            p.statement_integrity_status = "INVALID"
        elif rem_open:
            p.statement_integrity_status = "NEEDS_REVIEW"
        else:
            p.statement_integrity_status = "REPAIRED"
        p.statement_integrity_hash = compute_problem_statement_hash(p)
        p.statement_last_validated_at = now

    db.commit()

    if triggered_test_revalidation:
        maybe_enqueue_on_mutation(db, p.id, trigger="statement_semantic_repair", requested_by=admin_id)

    return {
        "problem_id": p.id,
        "applied_count": len(revision_ids),
        "revision_ids": revision_ids,
        "skipped_stale_findings": skipped_stale,
        "triggered_test_revalidation": triggered_test_revalidation,
        "statement_integrity_status": p.statement_integrity_status,
    }


def dismiss_statement_finding(
    db: Session,
    problem_id: int,
    finding_id: int,
) -> Dict[str, Any]:
    f = db.get(StatementIntegrityFinding, finding_id)
    if not f or f.problem_id != problem_id:
        raise ValueError(f"Finding #{finding_id} not found for problem #{problem_id}")
    f.repair_state = "dismissed"
    f.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "finding_id": f.id, "repair_state": f.repair_state}


def rollback_statement_repair(
    db: Session,
    problem_id: int,
    *,
    revision_id: Optional[int] = None,
    admin_id: Optional[int] = None,
) -> Dict[str, Any]:
    p = db.get(Problem, problem_id)
    if not p:
        raise ValueError(f"Problem #{problem_id} not found")

    if revision_id is not None:
        rev = db.get(StatementRepairRevision, revision_id)
        if not rev or rev.problem_id != p.id:
            raise ValueError(f"Statement repair revision #{revision_id} not found")
    else:
        rev = db.scalar(
            select(StatementRepairRevision)
            .where(
                StatementRepairRevision.problem_id == p.id,
                StatementRepairRevision.rolled_back_at.is_(None),
            )
            .order_by(StatementRepairRevision.id.desc())
        )
        if not rev:
            raise ValueError("No active statement repair revision to roll back")

    if rev.rolled_back_at is not None:
        return {"problem_id": p.id, "revision_id": rev.id, "already_rolled_back": True}

    now = datetime.utcnow()
    if rev.field in ("statement_md", "statement_md_en", "editorial_md"):
        setattr(p, rev.field, rev.original_content)

    if rev.finding_id:
        finding = db.get(StatementIntegrityFinding, rev.finding_id)
        if finding:
            finding.repair_state = "rolled_back"
            finding.status = "NEEDS_REVIEW"
            finding.updated_at = now

    rev.rolled_back_at = now
    rev.rolled_back_by = admin_id
    p.statement_integrity_status = "NEEDS_REVIEW"
    p.statement_integrity_hash = compute_problem_statement_hash(p)
    db.commit()
    return {
        "problem_id": p.id,
        "revision_id": rev.id,
        "field": rev.field,
        "rolled_back_at": now.isoformat(),
    }


def bulk_apply_safe_statement_repairs(
    db: Session,
    *,
    admin_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Apply all pending deterministic presentation-only repairs across non-contest problems."""
    findings = list(
        db.scalars(
            select(StatementIntegrityFinding).where(
                StatementIntegrityFinding.repair_state == "proposed",
                StatementIntegrityFinding.status == "REPAIRED",
                StatementIntegrityFinding.change_classification == "presentation_only",
            )
        ).all()
    )
    by_prob: Dict[int, List[int]] = {}
    for f in findings:
        by_prob.setdefault(f.problem_id, []).append(f.id)

    applied_problems = 0
    applied_repairs = 0
    skipped_contest = 0
    for pid, fids in by_prob.items():
        if has_official_active_or_finalized_contest(db, pid):
            skipped_contest += 1
            continue
        res = apply_statement_repairs(db, pid, finding_ids=fids, admin_id=admin_id)
        if res["applied_count"] > 0:
            applied_problems += 1
            applied_repairs += res["applied_count"]

    return {
        "applied_problems": applied_problems,
        "applied_repairs": applied_repairs,
        "skipped_official_contests": skipped_contest,
    }


# ---------------------------------------------------------------------------
# Persistent Job Queue (Shared with test_integrity_worker.py)
# ---------------------------------------------------------------------------
def enqueue_statement_validation_job(
    db: Session,
    problem_id: int,
    *,
    trigger: str = "manual",
    auto_repair: bool = False,
    requested_by: Optional[int] = None,
    force: bool = False,
) -> Optional[StatementValidationJob]:
    p = db.get(Problem, problem_id)
    if not p:
        return None
    vhash = compute_problem_statement_hash(p)

    if not force and p.statement_integrity_hash == vhash and p.statement_integrity_status in ("VERIFIED", "REPAIRED"):
        return None

    existing = db.scalar(
        select(StatementValidationJob).where(
            StatementValidationJob.problem_id == p.id,
            StatementValidationJob.version_hash == vhash,
            StatementValidationJob.status.in_(["pending", "running", "retry_wait"]),
        )
    )
    if existing:
        if auto_repair and not existing.auto_repair:
            existing.auto_repair = True
            existing.updated_at = datetime.utcnow()
            db.commit()
        return existing

    now = datetime.utcnow()
    job = StatementValidationJob(
        problem_id=p.id,
        trigger=trigger,
        status="pending",
        version_hash=vhash,
        auto_repair=bool(auto_repair),
        attempts=0,
        max_attempts=5,
        requested_by=requested_by,
        created_at=now,
        updated_at=now,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def maybe_enqueue_statement_validation(
    db: Session,
    problem_id: int,
    *,
    trigger: str,
    requested_by: Optional[int] = None,
) -> Optional[StatementValidationJob]:
    if not is_auto_statement_validation_enabled(db):
        return None
    return enqueue_statement_validation_job(
        db,
        problem_id,
        trigger=trigger,
        auto_repair=True,
        requested_by=requested_by,
        force=False,
    )


def process_single_statement_job(db: Session, job_id: int) -> Dict[str, Any]:
    job = db.get(StatementValidationJob, job_id)
    if not job:
        return {"status": "missing"}
    if job.status in ("completed", "failed", "cancelled"):
        return {"status": job.status}

    now = datetime.utcnow()
    job.status = "running"
    job.attempts = int(job.attempts or 0) + 1
    job.started_at = now
    job.updated_at = now
    job.error_message = None
    db.commit()

    try:
        summary = validate_problem_statements(
            db,
            job.problem_id,
            job_id=job.id,
            auto_repair=bool(job.auto_repair),
            admin_id=job.requested_by,
        )
        job = db.get(StatementValidationJob, job_id)
        if job:
            done_at = datetime.utcnow()
            job.status = "completed"
            job.summary_json = json.dumps(summary, ensure_ascii=False)
            job.finished_at = done_at
            job.updated_at = done_at
            job.next_retry_at = None
            db.commit()
        return {"status": "completed", "summary": summary}
    except Exception as e:
        job = db.get(StatementValidationJob, job_id)
        if job:
            fail_at = datetime.utcnow()
            job.error_message = str(e)[:400]
            job.updated_at = fail_at
            if job.attempts >= (job.max_attempts or 5):
                job.status = "failed"
                job.finished_at = fail_at
                job.next_retry_at = None
            else:
                backoff_sec = min(30 * (2 ** max(0, job.attempts - 1)), 900)
                job.status = "retry_wait"
                job.next_retry_at = fail_at + timedelta(seconds=backoff_sec)
            db.commit()
        return {"status": job.status if job else "failed", "error": str(e)}


def recover_interrupted_statement_jobs(db: Session) -> int:
    stuck = list(
        db.scalars(select(StatementValidationJob).where(StatementValidationJob.status == "running")).all()
    )
    now = datetime.utcnow()
    for job in stuck:
        job.status = "pending"
        job.updated_at = now
        job.error_message = "Resumed after backend restart"
    if stuck:
        db.commit()
    return len(stuck)


def queue_unverified_statements_incremental(
    db: Session,
    *,
    limit: int = 10,
    trigger: str = "periodic_audit",
) -> int:
    """Stream problem IDs in bounded batches without loading all statements into RAM at once."""
    if not is_auto_statement_validation_enabled(db):
        return 0
    pids = list(
        db.scalars(
            select(Problem.id)
            .order_by(Problem.statement_last_validated_at.asc().nullsfirst(), Problem.id.asc())
        ).all()
    )
    queued = 0
    for pid in pids:
        if queued >= limit:
            break
        p = db.get(Problem, pid)
        if not p:
            continue
        vhash = compute_problem_statement_hash(p)
        if p.statement_integrity_hash == vhash and p.statement_integrity_status in ("VERIFIED", "REPAIRED"):
            continue
        job = enqueue_statement_validation_job(db, pid, trigger=trigger, auto_repair=True, force=False)
        if job:
            queued += 1
    return queued
