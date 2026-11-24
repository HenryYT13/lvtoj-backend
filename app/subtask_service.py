"""Subtask parsing, test-case grouping, and all-or-nothing subtask scoring for LVTOJ."""

import json
import re
from typing import Any, Dict, List, Optional, Tuple


def parse_subtasks_from_statement(statement_md: str) -> List[Dict[str, Any]]:
    """Extract subtask definitions (id, name, percent, description) from Markdown statement."""
    if not statement_md:
        return []

    raw_items: List[Dict[str, Any]] = []
    lines = statement_md.splitlines()

    # Pattern A1: "Subtask 1: có 70% test..." or "Ràng buộc 1: 30% số test ứng với 30% số điểm..."
    pat_named = re.compile(
        r"(?:Subtask|SUBTASK|Ràng\s*buộc|RÀNG\s*BUỘC)\s*(\d+)[\s:]*.*?(?:có\s*)?(\d+(?:[.,]\d+)?)\s*%(?:.*?số\s*điểm)?",
        re.IGNORECASE,
    )
    # Pattern A2: "Subtask 1 (30%): ..." or "Subtask 1 (30 điểm): ..."
    pat_sub_basic = re.compile(
        r"(?:Subtask|SUBTASK|Ràng\s*buộc|RÀNG\s*BUỘC)\s*(\d+)\s*(?:\(\s*(\d+(?:[.,]\d+)?)\s*(%|điểm|đ|pts|points)?\s*\))?\s*[:\-–]?\s*(.*)",
        re.IGNORECASE,
    )
    # Pattern B: "30% số điểm: ..." or "30% số test: ..." or "30% điểm: ..."
    pat_percent_lead = re.compile(
        r"^[\s\-*•]*(?:\*\*)?\s*(\d+(?:[.,]\d+)?)\s*%\s*(?:số\s*điểm|số\s*test|điểm|test)?(?:\*\*)?\s*[:\-–]?\s*(.*)",
        re.IGNORECASE,
    )
    # Pattern C: trailing "(30%)" or "(30 điểm)" on a subtask line
    pat_trailing_pct = re.compile(r"\(\s*(\d+(?:[.,]\d+)?)\s*(%|điểm|đ|pts|points)?\s*\)", re.IGNORECASE)

    for raw_line in lines:
        cleaned = re.sub(r"[*$`]", "", raw_line).strip()
        if not cleaned:
            continue

        # Check pat_named first (e.g. Ràng buộc 1: 30% số test...)
        m_named = pat_named.search(cleaned)
        if m_named:
            idx = int(m_named.group(1))
            val = float(m_named.group(2).replace(",", "."))
            raw_items.append({
                "id": idx,
                "name": f"Subtask {idx}",
                "raw_value": val,
                "is_percent": True,
                "description": cleaned[:200],
            })
            continue

        m_sub = pat_sub_basic.search(cleaned)
        if m_sub:
            idx = int(m_sub.group(1))
            val_str = m_sub.group(2)
            desc = (m_sub.group(4) or "").strip()
            if not val_str:
                m_trail = pat_trailing_pct.search(desc)
                if m_trail:
                    val_str = m_trail.group(1)
            if val_str:
                val = float(val_str.replace(",", "."))
                raw_items.append({
                    "id": idx,
                    "name": f"Subtask {idx}",
                    "raw_value": val,
                    "is_percent": True,
                    "description": desc[:200],
                })
            continue

        m_pct = pat_percent_lead.match(cleaned)
        if m_pct and ("điểm" in cleaned.lower() or "test" in cleaned.lower() or "%" in cleaned):
            val = float(m_pct.group(1).replace(",", "."))
            if 0 < val <= 100:
                idx = len(raw_items) + 1
                raw_items.append({
                    "id": idx,
                    "name": f"Subtask {idx}",
                    "raw_value": val,
                    "is_percent": True,
                    "description": (m_pct.group(2) or "").strip()[:200],
                })

    if len(raw_items) < 2:
        return []

    total_raw = sum(item["raw_value"] for item in raw_items)
    if total_raw <= 0:
        return []

    # Normalize to percentages summing to 100.0
    result: List[Dict[str, Any]] = []
    running = 0.0
    for i, item in enumerate(raw_items):
        if i == len(raw_items) - 1:
            pct = round(max(0.0, 100.0 - running), 2)
        else:
            pct = round((item["raw_value"] / total_raw) * 100.0, 2)
            running += pct
        result.append({
            "id": i + 1,
            "name": item["name"],
            "percent": pct,
            "description": item["description"],
        })
    return result


def get_problem_subtasks(problem: Any) -> List[Dict[str, Any]]:
    """Return configured subtasks JSON or auto-parsed subtasks from statement_md."""
    raw_cfg = getattr(problem, "subtask_config", None)
    if raw_cfg:
        try:
            parsed = json.loads(raw_cfg) if isinstance(raw_cfg, str) else raw_cfg
            if isinstance(parsed, list) and len(parsed) >= 1:
                return parsed
        except Exception:
            pass
    return parse_subtasks_from_statement(getattr(problem, "statement_md", "") or "")


def compute_subtask_assignments(total_tests: int, subtasks: List[Dict[str, Any]]) -> List[int]:
    """Return a 1-based subtask ID for each test index [0..total_tests-1] proportional to percent."""
    if total_tests <= 0 or not subtasks:
        return []
    n_sub = len(subtasks)
    if total_tests < n_sub:
        return [min(i + 1, n_sub) for i in range(total_tests)]

    # Allocate at least 1 test per subtask, distribute remainder by percent
    counts = [1] * n_sub
    remaining = total_tests - n_sub
    total_pct = sum(max(0.0, float(s.get("percent", 0))) for s in subtasks) or 100.0

    extra_allocated = 0
    for i, s in enumerate(subtasks):
        if i == n_sub - 1:
            add = remaining - extra_allocated
        else:
            add = int(round(remaining * (float(s.get("percent", 0)) / total_pct)))
            add = min(add, remaining - extra_allocated)
        counts[i] += max(0, add)
        extra_allocated += max(0, add)

    mapping: List[int] = []
    for i, c in enumerate(counts):
        sub_id = int(subtasks[i].get("id", i + 1))
        mapping.extend([sub_id] * c)
    return mapping[:total_tests]


def evaluate_subtasks(
    problem: Any,
    test_cases: List[Any],
    test_results: List[Dict[str, Any]],
) -> Tuple[float, List[Dict[str, Any]]]:
    """
    Score test_results using subtasks (all-or-nothing per subtask).
    Always keeps all individual test results intact so passed tests inside a failed subtask are still shown.
    Returns (total_score, subtask_breakdown).
    """
    max_points = float(getattr(problem, "points", 100.0) or 100.0)
    subtasks = get_problem_subtasks(problem)
    n_res = len(test_results)

    if not subtasks or n_res == 0:
        passed = sum(1 for r in test_results if r.get("verdict") == "AC")
        total = n_res
        score = round(max_points * (passed / total), 2) if total > 0 else 0.0
        return score, []

    # Determine subtask_id per test index
    explicit_ids = [getattr(tc, "subtask", None) for tc in test_cases[:n_res]]
    if any(sid is not None for sid in explicit_ids):
        auto_ids = compute_subtask_assignments(n_res, subtasks)
        assigned = [
            int(explicit_ids[i]) if explicit_ids[i] is not None else (auto_ids[i] if i < len(auto_ids) else 1)
            for i in range(n_res)
        ]
    else:
        assigned = compute_subtask_assignments(n_res, subtasks)

    # Group test results by subtask id
    grouped: Dict[int, List[Dict[str, Any]]] = {int(s.get("id", idx + 1)): [] for idx, s in enumerate(subtasks)}
    for idx, r in enumerate(test_results):
        sid = assigned[idx] if idx < len(assigned) else int(subtasks[-1].get("id", len(subtasks)))
        r["subtask"] = sid
        grouped.setdefault(sid, []).append(r)

    breakdown: List[Dict[str, Any]] = []
    total_score = 0.0
    for idx, s in enumerate(subtasks):
        sid = int(s.get("id", idx + 1))
        pct = float(s.get("percent", 0.0))
        sub_max = round(max_points * (pct / 100.0), 2)
        items = grouped.get(sid, [])
        tot = len(items)
        passed = sum(1 for it in items if it.get("verdict") == "AC")
        all_passed = tot > 0 and passed == tot
        earned = round(sub_max * (passed / tot), 2) if tot > 0 else 0.0
        total_score += earned
        breakdown.append({
            "id": sid,
            "name": s.get("name") or f"Subtask {sid}",
            "percent": pct,
            "description": s.get("description", ""),
            "passed": passed,
            "total": tot,
            "all_passed": all_passed,
            "earned_points": earned,
            "max_points": sub_max,
        })

    return round(total_score, 2), breakdown
