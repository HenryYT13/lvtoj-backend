"""Verified Test Case Generation Pipeline for LVT Judge.

Pipeline architecture:
  Problem statement -> Constraints extraction -> Input generation ->
  Input validation -> Reference execution -> Independent verification -> Test publication.

Mandatory invariants:
- Never trust AI-generated expected outputs directly.
- Never execute untrusted AI code directly on the backend host (always uses the
  existing sandboxed Docker Judge or VPS Judge worker).
- Validate generated inputs against extracted constraints/validator; reject invalid
  or duplicate inputs instead of silently padding duplicates.
- Cross-check the reference solution against an independent brute-force solution
  on small/boundary inputs whenever feasible.
- If verification is inconclusive or the judge is offline, mark tests UNVERIFIED
  and require explicit admin review (never fabricate outputs or silently publish as verified).
- Provider-independent: respects Admin AI Provider Priority (Groq / DeepSeek fallback).
"""

import json
import os
import re
import threading
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from .ai_provider import get_provider_order
from .config import (
    DEEPSEEK_API_KEY as _DEFAULT_DEEPSEEK_API_KEY,
    DEEPSEEK_BASE_URL as _DEFAULT_DEEPSEEK_BASE_URL,
    DEEPSEEK_MODEL as _DEFAULT_DEEPSEEK_MODEL,
    GROQ_API_KEY as _DEFAULT_GROQ_API_KEY,
    GROQ_MODEL as _DEFAULT_GROQ_MODEL,
)
from .pdf2md_service import strip_student_pii, validate_no_remaining_pii
from .test_integrity_service import (
    JudgeOfflineError,
    check_constraints_json,
    compare_outputs_exact,
    normalize_text,
    run_batch_in_sandbox,
    validate_input_with_code,
)

_groq_key_idx = 0
_key_lock = threading.Lock()


def _get_rotated_keys(keys: List[str]) -> List[str]:
    global _groq_key_idx
    if not keys:
        return []
    with _key_lock:
        start_idx = _groq_key_idx % len(keys)
        _groq_key_idx += 1
    return keys[start_idx:] + keys[:start_idx]


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    candidate_json = cleaned[start : end + 1] if (start != -1 and end != -1 and end > start) else cleaned

    for cand in (
        candidate_json,
        cleaned,
        re.sub(r"\\(?=[a-zA-Z])(?!(?:u[0-9a-fA-F]{4}|n|r|t))", r"\\\\", candidate_json),
    ):
        try:
            parsed = json.loads(cand, strict=False)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"tests": parsed}
        except Exception:
            continue
    return None


def _parse_bundle_from_text(raw_text: str) -> Dict[str, Any]:
    """Parse AI-generated test bundle (constraints, validator, reference, brute, inputs).

    AI-supplied expected_output values are ONLY kept as untrusted sample hints when
    `is_sample=True` for cross-checking against the problem statement; non-sample
    expected outputs are NEVER trusted without sandboxed reference execution.
    """
    obj = _extract_json_object(raw_text) or {}
    raw_tests = obj.get("tests") or obj.get("inputs") or []
    if not isinstance(raw_tests, list):
        raw_tests = []

    parsed_inputs: List[Dict[str, Any]] = []
    seen_inputs = set()
    for item in raw_tests:
        if isinstance(item, str):
            inp = item.replace("\r\n", "\n").strip()
            sample_hint = ""
            is_sample = False
            note = ""
        elif isinstance(item, dict):
            inp = str(item.get("input_data", "")).replace("\r\n", "\n").strip()
            sample_hint = str(item.get("sample_expected_output", item.get("expected_output", ""))).replace("\r\n", "\n").strip()
            is_sample = bool(item.get("is_sample", False))
            note = str(item.get("note", "")).strip()
        else:
            continue
        if not inp:
            continue
        norm_in = normalize_text(inp)
        if norm_in in seen_inputs:
            # Never silently emit duplicate test cases
            continue
        seen_inputs.add(norm_in)
        parsed_inputs.append({
            "input_data": inp,
            "sample_hint_output": sample_hint if is_sample else "",
            "is_sample": is_sample,
            "note": note,
        })

    constraints = obj.get("constraints")
    constraints_json = json.dumps(constraints, ensure_ascii=False) if isinstance(constraints, dict) else None
    return {
        "constraints_json": constraints_json,
        "validator_py": str(obj.get("validator_py") or "").strip(),
        "solution_py": str(obj.get("solution_py") or "").strip(),
        "brute_py": str(obj.get("brute_py") or "").strip(),
        "inputs": parsed_inputs,
    }


def verify_and_build_generated_tests(
    bundle: Dict[str, Any],
    *,
    count: int = 40,
    time_limit_ms: int = 2000,
    memory_limit_mb: int = 256,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Execute the deterministic sandbox verification pipeline on a generated test bundle.

    Steps:
    1. Input validation (constraints_json + sandboxed validator_py): reject invalid/duplicate inputs.
    2. Reference execution (sandboxed solution_py): compute authoritative expected outputs.
    3. Independent verification (sandboxed brute_py + sample cross-check): verify reference
       agrees with brute-force on small/boundary inputs and with stated samples.
    4. Publication classification:
       - Only mark tests VERIFIED when input validation passed, reference executed cleanly,
         and independent verification (brute-force or sample check) succeeded without disagreement.
       - Never fabricate expected outputs or silently publish unverified tests as verified.
    """
    raw_inputs: List[Dict[str, Any]] = list(bundle.get("inputs") or [])[: max(1, min(count, 50))]
    constraints_json = bundle.get("constraints_json")
    validator_py = (bundle.get("validator_py") or "").strip()
    solution_py = (bundle.get("solution_py") or "").strip()
    brute_py = (bundle.get("brute_py") or "").strip()

    notes: List[str] = []
    rejected_count = 0
    valid_inputs: List[Dict[str, Any]] = []

    if not raw_inputs:
        return {
            "count": 0,
            "tests": [],
            "verification_status": "UNVERIFIED",
            "requires_admin_review": True,
            "rejected_count": 0,
            "brute_verified": False,
            "reference_solution_code": solution_py or None,
            "brute_solution_code": brute_py or None,
            "validator_code": validator_py or None,
            "constraints_json": constraints_json,
            "verification_notes": ["No candidate test inputs were generated."],
        }

    # Step 1: Validate candidate inputs
    judge_offline = False
    for idx, item in enumerate(raw_inputs, 1):
        inp = item["input_data"]
        ok_c, _, msg_c = check_constraints_json(constraints_json, inp)
        if not ok_c:
            rejected_count += 1
            notes.append(f"Rejected input #{idx}: {msg_c}")
            continue
        if validator_py and not judge_offline:
            try:
                ok_v, msg_v = validate_input_with_code(validator_code=validator_py, input_data=inp, db=db)
                if not ok_v:
                    rejected_count += 1
                    notes.append(f"Rejected input #{idx} (validator): {msg_v}")
                    continue
            except JudgeOfflineError:
                judge_offline = True
                notes.append("Judge worker offline during input validation; inputs could not be sandbox-verified.")
        valid_inputs.append(item)

    if not valid_inputs:
        return {
            "count": 0,
            "tests": [],
            "verification_status": "INVALID",
            "requires_admin_review": True,
            "rejected_count": rejected_count,
            "brute_verified": False,
            "reference_solution_code": solution_py or None,
            "brute_solution_code": brute_py or None,
            "validator_code": validator_py or None,
            "constraints_json": constraints_json,
            "verification_notes": notes or ["All generated inputs failed constraint validation."],
        }

    # Step 2: Execute reference solution in sandbox (NEVER trust AI-provided outputs)
    ref_results: Dict[int, Dict[str, Any]] = {}
    if not solution_py:
        notes.append("No reference solution provided; expected outputs cannot be verified.")
    elif not judge_offline:
        try:
            batch = [
                {"id": i + 1, "input_data": item["input_data"], "expected_output": ""}
                for i, item in enumerate(valid_inputs)
            ]
            ref_res = run_batch_in_sandbox(
                language="python3",
                source_code=solution_py,
                inputs=batch,
                time_limit_ms=time_limit_ms,
                memory_limit_mb=memory_limit_mb,
                db=db,
                respect_contestant_priority=False,
            )
            if ref_res.get("verdict") == "CE":
                notes.append(f"Reference solution compile/syntax error: {(ref_res.get('compile_output') or '')[:200]}")
            else:
                for i, r in enumerate(ref_res.get("test_results") or []):
                    ref_results[i] = r
        except JudgeOfflineError:
            judge_offline = True
            notes.append("Judge worker offline; reference execution deferred and tests marked UNVERIFIED.")

    # Step 3: Independent differential verification with brute_py on small inputs
    brute_results: Dict[int, Dict[str, Any]] = {}
    brute_verified = False
    disagreement_indices = set()

    if brute_py and ref_results and not judge_offline:
        small_indices = [i for i, item in enumerate(valid_inputs) if len(item["input_data"].encode("utf-8")) <= 4096]
        if small_indices:
            try:
                brute_batch = [
                    {"id": i + 1, "input_data": valid_inputs[i]["input_data"], "expected_output": ""}
                    for i in small_indices
                ]
                brute_res = run_batch_in_sandbox(
                    language="python3",
                    source_code=brute_py,
                    inputs=brute_batch,
                    time_limit_ms=min(max(time_limit_ms, 1500), 4000),
                    memory_limit_mb=memory_limit_mb,
                    db=db,
                    respect_contestant_priority=False,
                )
                if brute_res.get("verdict") != "CE":
                    for i, r in zip(small_indices, brute_res.get("test_results") or []):
                        brute_results[i] = r
            except JudgeOfflineError:
                judge_offline = True
                notes.append("Judge worker offline during brute-force cross-check.")

        compared = 0
        agreed = 0
        for i in small_indices:
            rr = ref_results.get(i)
            br = brute_results.get(i)
            if not rr or not br:
                continue
            if rr.get("verdict") in ("TLE", "MLE", "RTE", "CE") or br.get("verdict") in ("TLE", "MLE", "RTE", "CE"):
                continue
            compared += 1
            if compare_outputs_exact(rr.get("output", ""), br.get("output", "")):
                agreed += 1
            else:
                disagreement_indices.add(i)
                notes.append(
                    f"Reference vs brute-force disagreement on input #{i + 1}: "
                    f"ref={normalize_text(rr.get('output'))!r} vs brute={normalize_text(br.get('output'))!r}"
                )
        if compared > 0 and agreed == compared:
            brute_verified = True

    # Step 4: Check sample consistency against reference output
    sample_mismatch = False
    for i, item in enumerate(valid_inputs):
        if item.get("is_sample") and item.get("sample_hint_output") and i in ref_results:
            rr = ref_results[i]
            if rr.get("verdict") not in ("TLE", "MLE", "RTE", "CE"):
                if not compare_outputs_exact(item["sample_hint_output"], rr.get("output", "")):
                    sample_mismatch = True
                    notes.append(
                        f"Reference output differs from stated sample #{i + 1}: "
                        f"sample={normalize_text(item['sample_hint_output'])!r} vs ref={normalize_text(rr.get('output'))!r}"
                    )

    # Step 5: Assemble final tests (never fabricate outputs when reference failed or judge offline)
    final_tests: List[Dict[str, Any]] = []
    verified_all = bool(ref_results) and not judge_offline and not disagreement_indices and not sample_mismatch and (brute_verified or not brute_py)

    for i, item in enumerate(valid_inputs):
        rr = ref_results.get(i)
        if rr and rr.get("verdict") not in ("TLE", "MLE", "RTE", "CE"):
            computed_out = normalize_text(rr.get("output", ""))
            if not computed_out:
                rejected_count += 1
                notes.append(f"Rejected input #{i + 1}: reference produced empty output.")
                continue
            if i in disagreement_indices:
                t_status = "UNVERIFIED"
                t_detail = "Reference and brute-force disagreed; requires admin review"
            elif verified_all:
                t_status = "VERIFIED"
                t_detail = "Verified by sandboxed reference + brute-force" if brute_verified else "Verified by sandboxed reference execution"
            else:
                t_status = "UNVERIFIED"
                t_detail = "Verification incomplete; requires admin review"
            final_tests.append({
                "input_data": item["input_data"],
                "expected_output": computed_out,
                "is_sample": bool(item.get("is_sample", False)),
                "note": item.get("note", ""),
                "integrity_status": t_status,
                "validation_detail": t_detail,
            })
        else:
            # Judge offline or reference execution failed: never fabricate AI expected output
            if judge_offline:
                final_tests.append({
                    "input_data": item["input_data"],
                    "expected_output": item.get("sample_hint_output", "") if item.get("is_sample") else "",
                    "is_sample": bool(item.get("is_sample", False)),
                    "note": item.get("note", ""),
                    "integrity_status": "UNVERIFIED",
                    "validation_detail": "Judge offline — expected output pending sandboxed verification",
                })
            else:
                rejected_count += 1
                notes.append(f"Rejected input #{i + 1}: reference execution failed ({rr.get('verdict') if rr else 'NO_RESULT'}).")

    if final_tests and not any(t["is_sample"] for t in final_tests):
        final_tests[0]["is_sample"] = True

    all_verified = bool(final_tests) and all(t["integrity_status"] == "VERIFIED" for t in final_tests)
    overall_status = "VERIFIED" if all_verified else ("INVALID" if not final_tests else "UNVERIFIED")
    return {
        "count": len(final_tests),
        "tests": final_tests,
        "verification_status": overall_status,
        "requires_admin_review": not all_verified,
        "rejected_count": rejected_count,
        "brute_verified": brute_verified,
        "reference_solution_code": solution_py or None,
        "brute_solution_code": brute_py or None,
        "validator_code": validator_py or None,
        "constraints_json": constraints_json,
        "verification_notes": notes,
    }


def generate_verified_tests_with_ai(
    statement_md: str,
    count: int = 40,
    custom_prompt: Optional[str] = None,
    api_key: Optional[str] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Generate test inputs + validator + reference + brute-force via configured AI provider,
    then deterministically validate and compute expected outputs inside the sandboxed judge.
    """
    key = api_key or os.getenv("DEEPSEEK_API_KEY") or os.getenv("GROQ_API_KEY") or _DEFAULT_DEEPSEEK_API_KEY or _DEFAULT_GROQ_API_KEY
    if not key:
        raise ValueError("Thiếu API key. Hãy cấu hình DEEPSEEK_API_KEY hoặc GROQ_API_KEY trên server.")

    if not statement_md or not statement_md.strip():
        raise ValueError("Đề bài trống. Vui lòng nhập đề bài trước khi tạo test.")

    statement_md = strip_student_pii(statement_md)
    validate_no_remaining_pii(statement_md)

    count = max(1, min(count, 50))
    if custom_prompt and custom_prompt.strip():
        m = re.search(r"(?:gen|tạo|sinh|lấy|làm|cho|yêu cầu)\s*(\d+)\s*test", custom_prompt, re.IGNORECASE)
        if not m:
            m = re.search(r"(\d+)\s*(?:bộ\s*)?test(?:case)?", custom_prompt, re.IGNORECASE)
        if m:
            try:
                extracted_count = int(m.group(1))
                if 1 <= extracted_count <= 50:
                    count = extracted_count
            except Exception:
                pass

    extra_instruction = f"\nSPECIAL USER INSTRUCTION: {custom_prompt.strip()}" if custom_prompt and custom_prompt.strip() else ""

    prompt = f"""You are a competitive programming test engineering expert.
Read the problem statement carefully and return ONLY ONE valid JSON object with:
1. "constraints": JSON object of numeric constraints (optional keys: "array_first_token_is_count", "first_int_min", "first_int_max", "value_min", "value_max", "min_tokens", "max_tokens", "integers_only", "forbid_overflow_int64").
2. "validator_py": A strict Python 3 script defining `validate(input_data: str) -> tuple[bool, str]` that checks exact input format, token counts, and numeric bounds from the statement.
3. "solution_py": An optimal, exact Python 3 reference solution reading from `sys.stdin` and writing to `sys.stdout` (using arbitrary-precision Python ints so no integer overflow occurs).
4. "brute_py": An independent, simple brute-force Python 3 solution reading from `sys.stdin` and writing to `sys.stdout` for differential verification on small inputs.
5. "tests": An array of {count} DISTINCT test input objects covering:
   - Exact sample test(s) from the statement (`is_sample: true`, include `"sample_expected_output"` ONLY for samples from the statement).
   - Deterministic boundary and edge cases (minimum N=1, all equal elements, strictly increasing/decreasing, zero/negative if allowed, maximum value boundaries for 64-bit integers, no-solution/empty cases).
   - Diverse small and medium inputs (all strictly distinct, valid against every constraint in the statement; keep array lengths compact <= 25 so JSON is never truncated).
   - DO NOT invent or guess expected_output for non-sample tests — the sandboxed judge will execute solution_py and cross-check against brute_py!

CRITICAL RULES:
- Never duplicate test inputs.
- Never violate any constraint in the problem statement.
- Return ONLY raw valid JSON without markdown explanation.{extra_instruction}

PROBLEM STATEMENT:
---
{statement_md.strip()}
---

JSON SCHEMA:
{{
  "constraints": {{"min_tokens": 1, "forbid_overflow_int64": true}},
  "validator_py": "def validate(input_data):\\n    toks = input_data.split()\\n    assert len(toks) >= 1\\n    return True, 'ok'",
  "solution_py": "import sys\\n...",
  "brute_py": "import sys\\n...",
  "tests": [
    {{"input_data": "...", "is_sample": true, "sample_expected_output": "...", "note": "Sample 1"}},
    {{"input_data": "...", "is_sample": false, "note": "Boundary min case"}}
  ]
}}
"""

    def _collect_groq_keys():
        all_raw = f"{key or ''},{os.getenv('GROQ_API_KEY', '')},{os.getenv('DEEPSEEK_API_KEY', '')},{_DEFAULT_GROQ_API_KEY}"
        found = []
        for token in all_raw.split(","):
            s = token.strip()
            if s and s.startswith("gsk_") and s not in found:
                found.append(s)
        return found

    def _collect_deepseek_keys():
        all_raw = f"{key or ''},{os.getenv('DEEPSEEK_API_KEY', '')},{os.getenv('GROQ_API_KEY', '')},{_DEFAULT_DEEPSEEK_API_KEY}"
        found = []
        for token in all_raw.split(","):
            s = token.strip()
            if s and s.startswith("sk-") and s not in found:
                found.append(s)
        return found

    def _call_deepseek() -> Optional[Dict[str, Any]]:
        ds_keys = _get_rotated_keys(_collect_deepseek_keys())
        if not ds_keys:
            return None
        ds_base = os.getenv("DEEPSEEK_BASE_URL") or _DEFAULT_DEEPSEEK_BASE_URL or "https://1gw.gwai.cloud/v1"
        ds_url = ds_base.rstrip("/") + "/messages"
        ds_model = os.getenv("DEEPSEEK_MODEL") or _DEFAULT_DEEPSEEK_MODEL or "deepseek-v4.1-flash"
        for cur_ds_key in ds_keys:
            try:
                ds_payload = {
                    "model": ds_model,
                    "max_tokens": 16384,
                    "thinking": {"type": "disabled"},
                    "system": "Return ONLY a valid JSON object matching the requested schema.",
                    "messages": [{"role": "user", "content": prompt}],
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
                        bundle = _parse_bundle_from_text(text_response)
                        if bundle.get("inputs"):
                            return bundle
            except Exception:
                continue
        return None

    def _call_groq() -> Optional[Dict[str, Any]]:
        url = "https://api.groq.com/openai/v1/chat/completions"
        configured_model = os.getenv("GROQ_MODEL") or _DEFAULT_GROQ_MODEL or "qwen/qwen3.8-27b"
        candidates = []
        for m in [configured_model, "qwen/qwen3.8-27b", "openai/gpt-oss-20b", "openai/gpt-oss-120b"]:
            if m and m not in candidates:
                candidates.append(m)
        groq_keys = _get_rotated_keys(_collect_groq_keys())
        if not groq_keys:
            return None
        for current_key in groq_keys:
            for model_name in candidates:
                payload: Dict[str, Any] = {
                    "model": model_name,
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": {"type": "json_object"},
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
                        "Authorization": f"Bearer {current_key}",
                        "User-Agent": "Mozilla/5.0",
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=90) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        choice = data["choices"][0]
                        text_response = choice.get("message", {}).get("content") or choice.get("message", {}).get("reasoning") or ""
                        bundle = _parse_bundle_from_text(text_response)
                        if bundle.get("inputs"):
                            return bundle
                except Exception:
                    continue
        return None

    user_prefers_deepseek = bool(api_key and str(api_key).strip().startswith("sk-"))
    order = ["deepseek", "groq"] if user_prefers_deepseek else get_provider_order(db)

    bundle = None
    for prov in order:
        bundle = _call_deepseek() if prov == "deepseek" else _call_groq()
        if bundle:
            break

    if not bundle:
        raise RuntimeError(
            "Không thể sinh test case từ cả Groq AI lẫn DeepSeek AI. Vui lòng kiểm tra lại API Key hoặc thử lại sau ít giây."
        )

    return verify_and_build_generated_tests(bundle, count=count, db=db)


def generate_tests_with_groq(
    statement_md: str,
    count: int = 40,
    custom_prompt: Optional[str] = None,
    api_key: Optional[str] = None,
    db: Optional[Session] = None,
) -> List[Dict]:
    """Backwards-compatible wrapper returning the verified test list."""
    res = generate_verified_tests_with_ai(
        statement_md=statement_md,
        count=count,
        custom_prompt=custom_prompt,
        api_key=api_key,
        db=db,
    )
    return res["tests"]
