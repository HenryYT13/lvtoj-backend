import asyncio
import os
import pty
import resource
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Dict, List, Optional

from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

app = FastAPI(title="LVTOJ Docker Judge Worker", version="1.1.0")

JUDGE_API_TOKEN = os.getenv("JUDGE_API_TOKEN", "")
MAX_STDOUT_BYTES = 65536
MAX_STDERR_BYTES = 16384


CPP_STANDARDS = {
    "cpp14": "-std=c++14",
    "cpp14_themis": "-std=c++14",
    "cpp17": "-std=c++17",
    "cpp17_themis": "-std=c++17",
    "cpp20": "-std=c++20",
    "cpp20_themis": "-std=c++20",
    "cpp26": "-std=c++26",
    "cpp26_themis": "-std=c++26",
}
CPP_EXTRA_FLAGS = {
    "cpp14_themis": ["-s", "-static", "-lm"],
    "cpp17_themis": ["-s", "-static", "-lm"],
    "cpp20_themis": ["-s", "-static", "-lm"],
    "cpp26_themis": ["-s", "-static", "-lm"],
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


class PlaygroundRunRequest(BaseModel):
    language: str
    source_code: str
    stdin: str = ""
    filename: Optional[str] = None
    extra_files: Optional[Dict[str, str]] = None
    time_limit_ms: int = Field(default=2000, ge=200, le=5000)
    memory_limit_mb: int = Field(default=256, ge=64, le=512)


_COMPILER_VERSIONS: Optional[Dict[str, str]] = None


def _get_compiler_versions() -> Dict[str, str]:
    global _COMPILER_VERSIONS
    if _COMPILER_VERSIONS is not None:
        return _COMPILER_VERSIONS
    gxx_ver = "g++"
    py_ver = "Python 3"
    try:
        r = subprocess.run(["g++", "--version"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            gxx_ver = r.stdout.strip().splitlines()[0]
    except Exception:
        pass
    try:
        r = subprocess.run(["python3", "--version"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            py_ver = r.stdout.strip().splitlines()[0]
    except Exception:
        pass
    _COMPILER_VERSIONS = {
        "cpp14": f"{gxx_ver} (-std=c++14)",
        "cpp14_themis": f"{gxx_ver} (-std=c++14 -O2 -s -static -lm)",
        "cpp17": f"{gxx_ver} (-std=c++17)",
        "cpp17_themis": f"{gxx_ver} (-std=c++17 -O2 -s -static -lm)",
        "cpp20": f"{gxx_ver} (-std=c++20)",
        "cpp20_themis": f"{gxx_ver} (-std=c++20 -O2 -s -static -lm)",
        "cpp26": f"{gxx_ver} (-std=c++26)",
        "cpp26_themis": f"{gxx_ver} (-std=c++26 -O2 -s -static -lm)",
        "python3": py_ver,
    }
    return _COMPILER_VERSIONS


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
    return {
        "status": "ok",
        "worker": "docker-judge",
        "languages": sorted(SUPPORTED_LANGUAGES),
        "compiler_versions": _get_compiler_versions(),
    }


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
                ["g++", "-O2", CPP_STANDARDS[body.language], *CPP_EXTRA_FLAGS.get(body.language, []), "-pipe", src_path, "-o", bin_path],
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


def _truncate_text(raw: bytes, limit: int) -> tuple[str, bool]:
    truncated = len(raw) > limit
    text = raw[:limit].decode("utf-8", errors="replace")
    return text, truncated


@app.post("/run")
def run_playground(body: PlaygroundRunRequest, x_judge_token: Optional[str] = Header(default=None)):
    """Execute arbitrary code with custom stdin inside the non-root Docker sandbox."""
    if JUDGE_API_TOKEN and x_judge_token != JUDGE_API_TOKEN:
        raise HTTPException(401, "Invalid judge token")

    if body.language not in SUPPORTED_LANGUAGES:
        raise HTTPException(400, f"Unsupported language: {body.language}")

    versions = _get_compiler_versions()
    compiler_version = versions.get(body.language, body.language)

    workdir = tempfile.mkdtemp(prefix="lvtoj_play_")
    try:
        # Write any companion workspace files (headers / data files) safely inside workdir
        safe_extra: Dict[str, str] = {}
        for raw_name, raw_content in (body.extra_files or {}).items():
            base = os.path.basename(str(raw_name or "").strip())
            if not base or base in (".", "..") or "/" in base or "\\" in base:
                continue
            safe_extra[base] = str(raw_content or "")
            with open(os.path.join(workdir, base), "w", encoding="utf-8") as ef:
                ef.write(safe_extra[base])

        raw_fname = os.path.basename(str(body.filename or "").strip())
        compile_output = ""
        if body.language in CPP_STANDARDS:
            src_name = raw_fname if raw_fname.endswith((".cpp", ".cc", ".cxx", ".c")) else "main.cpp"
            src_path = os.path.join(workdir, src_name)
            bin_path = os.path.join(workdir, "main")
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(body.source_code)
            comp = subprocess.run(
                ["g++", "-O2", CPP_STANDARDS[body.language], *CPP_EXTRA_FLAGS.get(body.language, []), "-pipe", src_path, "-o", bin_path],
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=15,
            )
            compile_output = (comp.stderr or comp.stdout or "")[:MAX_STDERR_BYTES]
            if comp.returncode != 0:
                return {
                    "status": "CE",
                    "exit_code": comp.returncode,
                    "stdout": "",
                    "stderr": "",
                    "stdout_truncated": False,
                    "stderr_truncated": False,
                    "compile_output": compile_output or "Compilation error",
                    "execution_time_ms": 0,
                    "memory_kb": None,
                    "compiler_version": compiler_version,
                }
            cmd = [bin_path]
            timeout_sec = max(0.2, body.time_limit_ms / 1000.0)
        else:
            src_name = raw_fname if raw_fname.endswith(".py") else "main.py"
            src_path = os.path.join(workdir, src_name)
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(body.source_code)
            cmd = ["python3", src_path]
            timeout_sec = max(0.5, (body.time_limit_ms * 2.0) / 1000.0)

        run_dir = tempfile.mkdtemp(dir=workdir)
        for base, content in safe_extra.items():
            with open(os.path.join(run_dir, base), "w", encoding="utf-8") as ef:
                ef.write(content)
        t0 = time.perf_counter()
        timed_out = False
        proc = subprocess.Popen(
            cmd,
            cwd=run_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            preexec_fn=lambda: _set_limits(body.memory_limit_mb),
        )

        def _kill_proc():
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except Exception:
                pass

        timer = threading.Timer(timeout_sec, _kill_proc)
        timer.start()
        stdout_chunks = []
        stderr_chunks = []

        def _drain(stream, limit, sink):
            if not stream:
                return
            try:
                sink.append(stream.read(limit + 1))
                # Drain remaining bytes so child never blocks on a full pipe
                while stream.read(8192):
                    pass
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, MAX_STDOUT_BYTES, stdout_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, MAX_STDERR_BYTES, stderr_chunks), daemon=True)
        t_out.start()
        t_err.start()

        memory_kb: Optional[int] = None
        exit_code: Optional[int] = None
        try:
            if proc.stdin:
                try:
                    proc.stdin.write((body.stdin or "").encode("utf-8"))
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
            _, raw_status, rusage = os.wait4(proc.pid, 0)
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            if rusage and getattr(rusage, "ru_maxrss", 0) > 0:
                memory_kb = int(rusage.ru_maxrss)
            if os.WIFEXITED(raw_status):
                exit_code = os.WEXITSTATUS(raw_status)
            elif os.WIFSIGNALED(raw_status):
                exit_code = -os.WTERMSIG(raw_status)
            t_out.join(timeout=2)
            t_err.join(timeout=2)
        finally:
            timer.cancel()

        stdout_bytes = stdout_chunks[0] if stdout_chunks else b""
        stderr_bytes = stderr_chunks[0] if stderr_chunks else b""

        stdout_text, stdout_trunc = _truncate_text(stdout_bytes, MAX_STDOUT_BYTES)
        stderr_text, stderr_trunc = _truncate_text(stderr_bytes, MAX_STDERR_BYTES)

        if timed_out:
            status = "TLE"
            exit_code = None
        elif exit_code != 0:
            mem_limit_kb = body.memory_limit_mb * 1024
            lower_err = stderr_text.lower()
            if (
                "std::bad_alloc" in lower_err
                or "memoryerror" in lower_err
                or (memory_kb is not None and memory_kb >= mem_limit_kb * 0.9)
            ):
                status = "MLE"
            else:
                status = "RE"
        else:
            status = "OK"

        return {
            "status": status,
            "exit_code": exit_code,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "stdout_truncated": stdout_trunc,
            "stderr_truncated": stderr_trunc,
            "compile_output": compile_output,
            "execution_time_ms": elapsed_ms,
            "memory_kb": memory_kb,
            "compiler_version": compiler_version,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@app.websocket("/ws/run-interactive")
async def run_interactive_ws(websocket: WebSocket):
    """Interactive terminal execution over WebSocket using a PTY inside the non-root sandbox."""
    token = websocket.headers.get("x-judge-token") or websocket.query_params.get("token")
    if JUDGE_API_TOKEN and token != JUDGE_API_TOKEN:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    workdir = tempfile.mkdtemp(prefix="lvtoj_term_")
    proc = None
    master_fd = None
    try:
        init = await asyncio.wait_for(websocket.receive_json(), timeout=10)
        language = str(init.get("language") or "cpp17")
        source_code = str(init.get("source_code") or "")
        filename = str(init.get("filename") or "")
        extra_files = init.get("extra_files") or {}
        mem_mb = min(512, max(64, int(init.get("memory_limit_mb") or 256)))
        max_session_sec = min(120, max(5, int(init.get("session_timeout_sec") or 60)))

        if language not in SUPPORTED_LANGUAGES:
            await websocket.send_json({"type": "error", "message": f"Unsupported language: {language}"})
            await websocket.close()
            return

        safe_extra: Dict[str, str] = {}
        for raw_name, raw_content in extra_files.items():
            base = os.path.basename(str(raw_name or "").strip())
            if not base or base in (".", "..") or "/" in base or "\\" in base:
                continue
            safe_extra[base] = str(raw_content or "")
            with open(os.path.join(workdir, base), "w", encoding="utf-8") as ef:
                ef.write(safe_extra[base])

        raw_fname = os.path.basename(filename.strip())
        if language in CPP_STANDARDS:
            src_name = raw_fname if raw_fname.endswith((".cpp", ".cc", ".cxx", ".c")) else "main.cpp"
            src_path = os.path.join(workdir, src_name)
            bin_path = os.path.join(workdir, "main")
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(source_code)
            await websocket.send_json({"type": "status", "status": "COMPILING", "message": f"Compiling {src_name}..."})
            comp = await asyncio.to_thread(
                subprocess.run,
                ["g++", "-O2", CPP_STANDARDS[language], *CPP_EXTRA_FLAGS.get(language, []), "-pipe", src_path, "-o", bin_path],
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if comp.returncode != 0:
                await websocket.send_json({
                    "type": "ce",
                    "compile_output": (comp.stderr or comp.stdout or "Compilation error")[:MAX_STDERR_BYTES],
                })
                await websocket.close()
                return
            cmd = [bin_path]
        else:
            src_name = raw_fname if raw_fname.endswith(".py") else "main.py"
            src_path = os.path.join(workdir, src_name)
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(source_code)
            cmd = ["python3", "-u", src_path]

        run_dir = tempfile.mkdtemp(dir=workdir)
        for base, content in safe_extra.items():
            with open(os.path.join(run_dir, base), "w", encoding="utf-8") as ef:
                ef.write(content)

        master_fd, slave_fd = pty.openpty()
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            cmd,
            cwd=run_dir,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            preexec_fn=lambda: _set_limits(mem_mb),
        )
        os.close(slave_fd)
        await websocket.send_json({"type": "status", "status": "RUNNING", "message": f"Running {src_name}..."})

        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        def _reader():
            try:
                while not stop_event.is_set():
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    text = chunk.decode("utf-8", errors="replace")
                    asyncio.run_coroutine_threadsafe(
                        websocket.send_json({"type": "output", "data": text}),
                        loop,
                    )
            finally:
                loop.call_soon_threadsafe(stop_event.set)

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()

        async def _ws_receiver():
            try:
                while not stop_event.is_set():
                    msg = await websocket.receive_json()
                    mtype = msg.get("type")
                    if mtype == "input":
                        data = str(msg.get("data") or "")
                        if master_fd is not None and data:
                            os.write(master_fd, data.encode("utf-8"))
                    elif mtype == "kill":
                        if proc and proc.poll() is None:
                            proc.kill()
                        stop_event.set()
                        break
            except WebSocketDisconnect:
                if proc and proc.poll() is None:
                    proc.kill()
                stop_event.set()
            except Exception:
                stop_event.set()

        async def _proc_waiter():
            start = time.monotonic()
            while proc.poll() is None:
                if time.monotonic() - start > max_session_sec:
                    proc.kill()
                    await websocket.send_json({"type": "output", "data": f"\r\n[Session timed out after {max_session_sec}s]\r\n"})
                    break
                if stop_event.is_set():
                    break
                await asyncio.sleep(0.05)
            stop_event.set()

        await asyncio.gather(_ws_receiver(), _proc_waiter())
        rc = proc.poll()
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        try:
            await websocket.send_json({
                "type": "exit",
                "exit_code": rc if rc is not None else -1,
                "execution_time_ms": elapsed_ms,
            })
        except Exception:
            pass
    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await websocket.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        if master_fd is not None:
            try:
                os.close(master_fd)
            except Exception:
                pass
        shutil.rmtree(workdir, ignore_errors=True)
        try:
            await websocket.close()
        except Exception:
            pass
