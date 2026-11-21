import os
import resource
import shutil
import subprocess
import tempfile
import time
from typing import List, Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

app = FastAPI(title="LVTOJ Docker Judge Worker", version="1.0.0")

JUDGE_API_TOKEN = os.getenv("JUDGE_API_TOKEN", "")


CPP_STANDARDS = {
    "cpp14": "-std=c++14",
    "cpp17": "-std=c++17",
    "cpp20": "-std=c++20",
    "cpp26": "-std=c++26",
}
SUPPORTED_LANGUAGES = set(CPP_STANDARDS.keys()) | {"python3"}


class TestCaseIn(BaseModel):
    id: Optional[int] = None
    input_data: str = ""
    expected_output: str = ""


class JudgeRequest(BaseModel):
    language: str  # 'cpp14' | 'cpp17' | 'cpp20' | 'cpp26' | 'python3'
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


def _set_limits(mem_mb: int):
    mem_bytes = max(64, mem_mb) * 1024 * 1024
    try:
        resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
    except Exception:
        pass
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024 * 1024, 32 * 1024 * 1024))
    except Exception:
        pass


@app.get("/health")
def health():
    return {"status": "ok", "worker": "docker-judge", "languages": sorted(SUPPORTED_LANGUAGES)}


@app.post("/judge")
def run_judge(body: JudgeRequest, x_judge_token: Optional[str] = Header(default=None)):
    if JUDGE_API_TOKEN and x_judge_token != JUDGE_API_TOKEN:
        raise HTTPException(401, "Invalid judge token")

    if body.language not in SUPPORTED_LANGUAGES:
        raise HTTPException(400, f"Unsupported language: {body.language}")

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
        if body.language in CPP_STANDARDS:
            src_path = os.path.join(workdir, "main.cpp")
            bin_path = os.path.join(workdir, "main")
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(body.source_code)
            comp = subprocess.run(
                ["g++", "-O2", CPP_STANDARDS[body.language], "-pipe", src_path, "-o", bin_path],
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if comp.returncode != 0:
                return {
                    "verdict": "CE",
                    "execution_time_ms": 0,
                    "passed_tests": 0,
                    "total_tests": len(body.test_cases),
                    "compile_output": (comp.stderr or comp.stdout or "Compilation error")[:4000],
                    "test_results": [],
                }
            cmd = [bin_path]
            timeout_sec = max(0.2, body.time_limit_ms / 1000.0)
        else:
            src_path = os.path.join(workdir, "main.py")
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(body.source_code)
            cmd = ["python3", src_path]
            timeout_sec = max(0.5, (body.time_limit_ms * 2.0) / 1000.0)

        io_slug = body.io_filename.strip().upper() if body.io_filename else None
        passed = 0
        max_time_ms = 0
        overall_verdict = "AC"
        test_results = []

        for idx, tc in enumerate(body.test_cases):
            run_dir = tempfile.mkdtemp(dir=workdir)
            inp_names = []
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
                    input=tc.input_data or "",
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    preexec_fn=lambda: _set_limits(body.memory_limit_mb),
                )
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                max_time_ms = max(max_time_ms, elapsed_ms)

                if proc.returncode != 0:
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
