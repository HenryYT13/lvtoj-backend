"""Markdown & LaTeX/KaTeX normalization utilities for problem statements.

Repairs common OCR / LLM / sanitizer corruptions (nested `$...$`, raw `\\times`
outside math delimiters, Unicode superscripts/subscripts mixed with LaTeX,
literal escaped `\\n`, and untranslated `### Bài N:` headings in English mode)
while strictly preserving fenced code blocks and inline code spans.
"""

import re
from typing import List, Tuple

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


def _split_code_segments(text: str) -> List[Tuple[bool, str]]:
    """Split markdown into (is_code, segment) pairs preserving fenced & inline code."""
    pattern = re.compile(r"(```[\s\S]*?```|`[^`\n]+`)")
    out: List[Tuple[bool, str]] = []
    last = 0
    for m in pattern.finditer(text):
        if m.start() > last:
            out.append((False, text[last : m.start()]))
        out.append((True, m.group(0)))
        last = m.end()
    if last < len(text):
        out.append((False, text[last:]))
    return out


def _replace_unicode_scripts(s: str) -> str:
    # Convert Unicode superscripts: 10⁵ -> 10^{5}, 10¹⁴ -> 10^{14}
    s = re.sub(
        rf"([A-Za-z0-9\)\}}])([{_SUP_CHARS}]+)",
        lambda m: f"{m.group(1)}^{{{m.group(2).translate(_UNICODE_SUP)}}}",
        s,
    )
    # Convert Unicode subscripts: mᵢ -> m_{i}, a₁ -> a_{1}, aᵢⱼ -> a_{ij}
    s = re.sub(
        rf"([A-Za-z])([{_SUB_CHARS}]+)",
        lambda m: f"{m.group(1)}_{{{m.group(2).translate(_UNICODE_SUB)}}}",
        s,
    )
    return s


def _normalize_prose_segment(text: str, *, lang: str = "vi") -> str:
    s = text

    # 1. Unescape literal escaped newlines without touching LaTeX commands (\neq, \ne, \nu, \nabla, \not, \notin, \ni, \neg, ...)
    _latex_n_cmd = (
        r"\\n(?!(?:eq\b|e\b|u\b|abla\b|i\b|ot(?:in)?\b|eg\b|exists\b|ewline\b|"
        r"oindent\b|ormalsize\b|less\b|gtr\b|leq\b|geq\b|subseteq\b|supseteq\b|"
        r"mid\b|parallel\b|atural\b|cong\b|sim\b|approx\b|prec\b|succ\b|vdash\b|models\b))"
    )
    for _ in range(3):
        next_s = s.replace("\\r\\n", "\n")
        next_s = re.sub(_latex_n_cmd, "\n", next_s)
        if next_s == s:
            break
        s = next_s

    # 2. Repair `$($...$)$` nested paren-math corruption (e.g. `$($i, j$)$` -> `$(i, j)$`)
    s = re.sub(r"\$\(\$([^$\n]+?)\$\)\$", r"$(\1)$", s)

    # 3. Repair nested `$` around `\times` inside math expressions:
    #    e.g. `($1 \le N \le $2 \times 10$^5$)` -> `($1 \le N \le 2 \times 10^{5}$)`
    #    e.g. `$4937775 = $3 \times 5$ \times 5 \times 65837$` -> `$4937775 = 3 \times 5 \times 5 \times 65837$`
    for _ in range(4):
        prev = s
        s = re.sub(
            r"(\$[^$\n]*?(?:\\le|\\ge|<=|>=|=|<|>)\s*)\$([A-Za-z0-9]+\s*\\times\s*[A-Za-z0-9]+)\$(\^\{?\d+\}?[^$\n]*\$)",
            r"\1\2\3",
            s,
        )
        s = re.sub(
            r"(\$[^$\n]*?[=+\-]\s*)\$([A-Za-z0-9]+\s*\\times\s*[A-Za-z0-9]+)\$(\s*\\times[^$\n]*\$)",
            r"\1\2\3",
            s,
        )
        # Pattern: `($1 \le n \le 2$ \times 10⁵)` or `$1 \le n \le 2$ \times 10^5`
        s = re.sub(
            rf"(\$[^$\n]*?)\$\s*(\\times\s*10(?:\^\{{?\d+\}}?|[{_SUP_CHARS}]+))",
            lambda m: f"{m.group(1)} {_replace_unicode_scripts(m.group(2))}$",
            s,
        )
        # Pattern: `$n \le 10$⁵` -> `$n \le 10^{5}$`
        s = re.sub(
            rf"(\$[^$\n]*?)\$((?:[{_SUP_CHARS}]+|[{_SUB_CHARS}]+)(?:\s*(?:\\le|\\ge|<=|>=|<|>|=)\s*[^\s;,\.\)\n]+)*)",
            lambda m: f"{m.group(1)}{_replace_unicode_scripts(m.group(2))}$",
            s,
        )
        # Pattern: `$1 \le m$ᵢ \le 10⁴` -> `$1 \le m_{i} \le 10^{4}$`
        s = re.sub(
            rf"(\$[^$\n]*?)\$\s*((?:[{_SUB_CHARS}]+)\s*(?:\\le|\\ge|<=|>=|<|>|=)\s*(?:10(?:[{_SUP_CHARS}]+|\^\{{?\d+\}}?)|\d+|[A-Za-z]))",
            lambda m: f"{m.group(1)}{_replace_unicode_scripts(m.group(2))}$",
            s,
        )
        if s == prev:
            break

    # 4. Normalize Unicode superscripts/subscripts & minus sign inside existing `$...$` math spans
    def _clean_inline_math(m: re.Match) -> str:
        inner = m.group(1)
        inner = inner.replace("−", "-").replace("×", r"\times ")
        inner = _replace_unicode_scripts(inner)
        inner = re.sub(r"10\^(\d+)", r"10^{\1}", inner)
        return f"${inner}$"

    s = re.sub(r"(?<!\$)\$(?!\$)([^$\n]+?)(?<!\\)\$(?!\$)", _clean_inline_math, s)

    # 5. Wrap remaining unwrapped LaTeX commands outside math (`\times`, `\le`, `\ge`, `\ne`, `\dots`)
    #    Process outside existing $...$ / $$...$$ spans only.
    math_split = re.compile(r"(\$\$[\s\S]*?\$\$|(?<!\\)\$[^$\n]+?(?<!\\)\$)")
    parts = math_split.split(s)
    rebuilt: List[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            rebuilt.append(part)
            continue

        p = part
        # Parenthesized unwrapped math like `(−10⁹ \le mᵢ \le 10⁹)` or `(aᵢⱼ \le 100)` or `(n \le 10⁵; k \le 10⁶)`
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

        # Standalone multiplication like `7 \times 3` or `2 \times 10^5` or `m \times n` outside math
        p = re.sub(
            rf"((?:\d+|[A-Za-z](?:_\{{\w+\}}|_\w|[{_SUB_CHARS}]+)?)\s*(?:\\times\s*(?:10(?:\^\{{?\d+\}}?|[{_SUP_CHARS}]+)|\d+|[A-Za-z](?:_\{{\w+\}}|_\w|[{_SUB_CHARS}]+)?))+)",
            lambda m: f"${_replace_unicode_scripts(m.group(1).strip())}$",
            p,
        )

        # Standalone unwrapped `\le` / `\ge` / `\ne` expression like `mᵢ \le 10⁴`
        p = re.sub(
            rf"([−\-]?(?:10(?:\^\{{?\d+\}}?|[{_SUP_CHARS}]+)|\d+|[A-Za-z](?:_\{{\w+\}}|_\w|[{_SUB_CHARS}]+)?)(?:\s*\\(?:le|ge|ne)\s*[−\-]?(?:10(?:\^\{{?\d+\}}?|[{_SUP_CHARS}]+)|\d+|[A-Za-z](?:_\{{\w+\}}|_\w|[{_SUB_CHARS}]+)?))+)",
            lambda m: f"${_replace_unicode_scripts(m.group(1).replace('−', '-').strip())}$",
            p,
        )

        # Standalone unwrapped `\dots` -> `$\dots$`
        p = re.sub(r"\\dots\b", r"$\\dots$", p)
        rebuilt.append(p)

    s = "".join(rebuilt)

    # 6. If English mode, ensure leading Vietnamese problem heading `### Bài N:` becomes `### Problem N:`
    if lang == "en":
        s = re.sub(r"^(#{1,4}\s*)Bài\s+(\d+)\s*([:.\-])", r"\1Problem \2\3", s, flags=re.IGNORECASE | re.MULTILINE)

    return s


def normalize_math_markdown(md: str, *, lang: str = "vi") -> str:
    """Safely normalize LaTeX/Markdown in a problem statement while preserving all code blocks."""
    if not md:
        return md or ""
    segments = _split_code_segments(md)
    out = []
    for is_code, seg in segments:
        if is_code:
            out.append(seg)
        else:
            out.append(_normalize_prose_segment(seg, lang=lang))
    return "".join(out)
