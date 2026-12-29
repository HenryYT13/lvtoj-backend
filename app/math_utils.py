"""Markdown & LaTeX/KaTeX normalization utilities for problem statements.

Delegates to the shared deterministic AST-respecting normalizer in
`statement_integrity_service` so runtime rendering and background integrity
audits share one single source of truth.
"""

from .statement_integrity_service import normalize_statement_deterministic


def normalize_math_markdown(md: str, *, lang: str = "vi") -> str:
    """Safely normalize LaTeX/Markdown in a problem statement while preserving all code blocks."""
    return normalize_statement_deterministic(md, lang=lang)
