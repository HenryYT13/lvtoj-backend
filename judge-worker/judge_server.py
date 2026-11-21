import os
import re
import resource
import shutil
import subprocess
import tempfile
import time
from typing import Dict, List, Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from judge_languages import (
    LANGUAGE_MAP,
    LanguageSpec,
    detect_all_languages,
    resolve_binary,
    resolve_java_toolchain,
)

app = FastAPI(title="LVTOJ Docker Judge Worker", version="2.0.0")

JUDGE_API_TOKEN = os.getenv("JUDGE_API_TOKEN", "")

_MLE_MARKERS = (
    "std::bad_alloc",
    "memoryerror",
    "outofmemoryerror",
    "cannot allocate memory",
    "out of memory",
    "memory limit exceeded",
    "fatal error: runtime: out of memory",
)


class TestCaseIn(BaseModel):
    id: Optional[int] = None
    input_data: str = ""
    expected_output: str = ""


class JudgeRequest(BaseModel):
    language: str
    source_code: str
    time_limit_ms: int = 1000
    memory_limit_mb: int = 512
    io_filename: Optional[str] = None
    test_cases: List[TestCaseIn]


def _normalize_output(s: str) -> List[str]:
    lines = [line.rstrip() for line in (s or "").replace("\r\n", "\n").split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return lines


def _set_limits(mem_mb: int, memory_limit_mode: str):
    if memory_limit_mode == "rlimit_as":
        mem_bytes = max(64, mem_mb) * 1024 * 1024
        try:
            resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
        except Exception:
            pass
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024 * 1024, 32 * 1024 * 1024))
    except Exception:
        pass


def _detect_java_class(source_code: str) -> str:
    m = re.search(r"\bpublic\s+class\s+([A-Za-z_]\w*)", source_code or "")
    if m:
        return m.group(1)
    m2 = re.search(r"\bclass\s+([A-Za-z_]\w*)", source_code or "")
    return m2.group(1) if m2 else "Main"


def _judge_output_only(source_code: str, test_cases: List[TestCaseIn]) -> Dict:
    passed = 0
    overall_verdict = "AC"
    test_results = []

    # Support optional multi-test delimiter `=== TEST N ===`, otherwise compare submitted text directly.
    sections = re.split(r"(?m)^===\s*TEST\s+\d+\s*===\s*$", source_code or "")
    has_sections = len(sections) > 1
    if has_sections and sections[0].strip() == "":
        sections = sections[1:]

    for idx, tc in enumerate(test_cases):
        actual_out = sections[idx] if (has_sections and idx < len(sections)) else (source_code or "")
        is_ac = _normalize_output(actual_out) == _normalize_output(tc.expected_output)
        verdict = "AC" if is_ac else "WA"
        if is_ac:
            passed += 1
        elif overall_verdict == "AC":
            overall_verdict = "WA"
        test_results.append({
            "index": idx + 1,
            "verdict": verdict,
            "time_ms": 0,
            "output": actual_out[:2000],
            "stderr": "",
        })

    return {
        "verdict": overall_verdict,
        "execution_time_ms": 0,
        "passed_tests": passed,
        "total_tests": len(test_cases),
        "compile_output": "",
        "test_results": test_results,
    }


def _compile_or_prepare(
    spec: LanguageSpec,
    rt: Dict,
    source_code: str,
    workdir: str,
    memory_limit_mb: int,
) -> tuple[Optional[List[str]], Optional[Dict[str, str]], Optional[str]]:
    """Return (run_cmd, extra_env, compile_error_text)."""
    env_extra: Dict[str, str] = {}
    if spec.mode == "interpreted":
        src_path = os.path.join(workdir, f"main{spec.extension}")
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(source_code)
        cmd = [rt["binary"], *spec.flags, src_path]
        return cmd, env_extra, None

    if spec.id in ("c", "c11", "cpp03", "cpp11", "cpp14", "cpp17", "cpp20", "cpp_themis"):
        src_path = os.path.join(workdir, f"main{spec.extension}")
        bin_path = os.path.join(workdir, "main")
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(source_code)
        # Keep -lm after source_code for GNU ld symbol resolution.
        flags_no_lm = [fl for fl in spec.flags if fl != "-lm"]
        tail_flags = ["-lm"] if "-lm" in spec.flags else []
        comp = subprocess.run(
            [rt["binary"], *flags_no_lm, src_path, "-o", bin_path, *tail_flags],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if comp.returncode != 0:
            return None, None, (comp.stderr or comp.stdout or "Compilation error")[:4000]
        return [bin_path], env_extra, None

    if spec.id in ("pascal", "pascal_themis"):
        src_path = os.path.join(workdir, "main.pas")
        bin_path = os.path.join(workdir, "main")
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(source_code)
        comp = subprocess.run(
            [rt["binary"], *spec.flags, f"-FE{workdir}", src_path],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if comp.returncode != 0 or not os.path.exists(bin_path):
            return None, None, (comp.stderr or comp.stdout or "Pascal compilation error")[:4000]
        return [bin_path], env_extra, None

    if spec.id == "rust":
        src_path = os.path.join(workdir, "main.rs")
        bin_path = os.path.join(workdir, "main")
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(source_code)
        comp = subprocess.run(
            [rt["binary"], *spec.flags, src_path, "-o", bin_path],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if comp.returncode != 0:
            return None, None, (comp.stderr or comp.stdout or "Rust compilation error")[:4000]
        return [bin_path], env_extra, None

    if spec.id == "go":
        src_path = os.path.join(workdir, "main.go")
        bin_path = os.path.join(workdir, "main")
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(source_code)
        go_env = {**os.environ, "GOCACHE": "/tmp/lvtoj_gocache", "GOPATH": "/tmp/lvtoj_gopath"}
        comp = subprocess.run(
            [rt["binary"], "build", "-o", bin_path, src_path],
            cwd=workdir,
            env=go_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if comp.returncode != 0:
            return None, None, (comp.stderr or comp.stdout or "Go compilation error")[:4000]
        env_extra["GOMEMLIMIT"] = f"{max(64, memory_limit_mb)}MiB"
        return [bin_path], env_extra, None

    if spec.id in ("java8", "java25"):
        major = 8 if spec.id == "java8" else 25
        tc = resolve_java_toolchain(major)
        if not tc:
            raise HTTPException(400, f"Java {major} toolchain is not installed")
        cls_name = _detect_java_class(source_code)
        src_path = os.path.join(workdir, f"{cls_name}.java")
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(source_code)
        comp = subprocess.run(
            [tc["javac"], *spec.flags, src_path],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if comp.returncode != 0:
            return None, None, (comp.stderr or comp.stdout or "Java compilation error")[:4000]
        xmx = max(64, memory_limit_mb)
        return [tc["java"], f"-Xmx{xmx}m", "-Xms16m", "-cp", workdir, cls_name], env_extra, None

    if spec.id == "kotlin":
        src_path = os.path.join(workdir, "Main.kt")
        jar_path = os.path.join(workdir, "Main.jar")
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(source_code)
        comp = subprocess.run(
            [rt["binary"], src_path, "-include-runtime", "-d", jar_path],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=45,
        )
        if comp.returncode != 0 or not os.path.exists(jar_path):
            return None, None, (comp.stderr or comp.stdout or "Kotlin compilation error")[:4000]
        java_bin = shutil.which("java") or "/usr/bin/java"
        xmx = max(64, memory_limit_mb)
        return [java_bin, f"-Xmx{xmx}m", "-Xms16m", "-jar", jar_path], env_extra, None

    raise HTTPException(400, f"Execution pipeline not implemented for {spec.id}")


@app.get("/health")
def health():
    langs = detect_all_languages()
    return {
        "status": "ok",
        "worker": "docker-judge",
        "available_languages": [l["id"] for l in langs if l["available"]],
        "languages": langs,
    }


@app.get("/languages")
def list_languages():
    return {"languages": detect_all_languages()}


@app.post("/judge")
def run_judge(body: JudgeRequest, x_judge_token: Optional[str] = Header(default=None)):
    if JUDGE_API_TOKEN and x_judge_token != JUDGE_API_TOKEN:
        raise HTTPException(401, "Invalid judge token")

    spec = LANGUAGE_MAP.get(body.language)
    if not spec:
        raise HTTPException(400, f"Unsupported language: {body.language}")

    if spec.mode == "output_only":
        return _judge_output_only(body.source_code, body.test_cases)

    if spec.mode == "text":
        return {
            "verdict": "PENDING",
            "execution_time_ms": 0,
            "passed_tests": 0,
            "total_tests": len(body.test_cases),
            "compile_output": "",
            "test_results": [],
        }

    if spec.mode == "scratch":
        raise HTTPException(
            400,
            "Scratch (.sb3) projects cannot be executed in the headless Docker judge sandbox.",
        )

    rt = resolve_binary(spec)
    if not rt["available"]:
        raise HTTPException(400, f"Runtime for {spec.display_name} ({spec.id}) is not installed in this judge worker.")

    if not body.test_cases:
        return {
            "verdict": "AC",
            "execution_time_ms": 0,
            "passed_tests": 0,
            "total_tests": 0,
            "compile_output": "",
            "test_results": [],
        }

    workdir = tempfile.mkdtemp(prefix="lvtoj_judge_")
    try:
        cmd, extra_env, compile_err = _compile_or_prepare(
            spec, rt, body.source_code, workdir, body.memory_limit_mb
        )
        if compile_err is not None or cmd is None:
            return {
                "verdict": "CE",
                "execution_time_ms": 0,
                "passed_tests": 0,
                "total_tests": len(body.test_cases),
                "compile_output": compile_err or "Compilation error",
                "test_results": [],
            }

        timeout_sec = max(0.2, (body.time_limit_ms * spec.time_multiplier) / 1000.0)
        run_env = {**os.environ, **(extra_env or {})}

        io_slug = body.io_filename.strip().upper() if body.io_filename else None
        passed = 0
        max_time_ms = 0
        overall_verdict = "AC"
        test_results = []

        for idx, tc in enumerate(body.test_cases):
            run_dir = tempfile.mkdtemp(dir=workdir)
            out_names = []
            if io_slug:
                inp_names = list(dict.fromkeys([
                    f"{io_slug.upper()}.INP",
                    f"{io_slug.upper()}.inp",
                    f"{io_slug.lower()}.inp",
                    f"{io_slug.lower()}.INP",
                ]))
                out_names = list(dict.fromkeys([
                    f"{io_slug.upper()}.OUT",
                    f"{io_slug.upper()}.out",
                    f"{io_slug.lower()}.out",
                    f"{io_slug.lower()}.OUT",
                ]))
                for fname in inp_names:
                    with open(os.path.join(run_dir, fname), "w", encoding="utf-8") as f:
                        f.write(tc.input_data or "")

            t0 = time.perf_counter()
            verdict = "AC"
            actual_out = ""
            err_out = ""
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=run_dir,
                    env=run_env,
                    input=tc.input_data or "",
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    preexec_fn=lambda: _set_limits(body.memory_limit_mb, spec.memory_limit_mode),
                )
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                max_time_ms = max(max_time_ms, elapsed_ms)

                if proc.returncode != 0:
                    stderr_low = (proc.stderr or "").lower()
                    if any(m in stderr_low for m in _MLE_MARKERS):
                        verdict = "MLE"
                    else:
                        verdict = "RTE"
                    err_out = (proc.stderr or "")[:500]
                else:
                    found_out_file = False
                    for fname in out_names:
                        fpath = os.path.join(run_dir, fname)
                        if os.path.exists(fpath):
                            with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                                content = f.read()
                            if content or not found_out_file:
                                actual_out = content
                                found_out_file = True
                            if content:
                                break
                    if not found_out_file or (not actual_out and proc.stdout):
                        actual_out = proc.stdout or ""

                    if _normalize_output(actual_out) == _normalize_output(tc.expected_output):
                        verdict = "AC"
                        passed += 1
                    else:
                        verdict = "WA"
            except subprocess.TimeoutExpired:
                elapsed_ms = int(timeout_sec * 1000)
                max_time_ms = max(max_time_ms, elapsed_ms)
                verdict = "TLE"

            if verdict != "AC" and overall_verdict == "AC":
                overall_verdict = verdict

            test_results.append({
                "index": idx + 1,
                "verdict": verdict,
                "time_ms": elapsed_ms,
                "output": actual_out[:2000],
                "stderr": err_out,
            })

        return {
            "verdict": overall_verdict,
            "execution_time_ms": max_time_ms,
            "passed_tests": passed,
            "total_tests": len(body.test_cases),
            "compile_output": "",
            "test_results": test_results,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
