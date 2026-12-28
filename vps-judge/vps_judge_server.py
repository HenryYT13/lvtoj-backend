"""Isolated VPS Fallback Judge Worker for LVT OJ.

Executes untrusted compilation and program runs strictly inside:
- Bubblewrap (`bwrap`) namespaces (unshare mount/pid/net/ipc/uts/user/cgroup,
  read-only dedicated rootfs, private /proc, minimal /dev, size-capped /tmp,
  isolated per-run /work, --cap-drop ALL, --new-session, --die-with-parent)
- Linux cgroups v2 per-execution sub-cgroups (cpu.max, memory.max,
  memory.swap.max=0, pids.max, atomic cgroup.kill, memory.events oom_kill)
- POSIX rlimits (RLIMIT_FSIZE, RLIMIT_NOFILE, RLIMIT_CORE, RLIMIT_CPU)
- Strict concurrency limit (default 1) with bounded FIFO queue.

NEVER executes submitted code directly on the VPS host.
"""

import collections
import hmac
import math
import os
import re
import resource
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="LVTOJ VPS Isolated Judge Worker", version="1.0.0")

# ---- Configuration ----
VPS_JUDGE_TOKEN = os.getenv("VPS_JUDGE_TOKEN", "").strip()
SANDBOX_ROOTFS = os.getenv("VPS_SANDBOX_ROOTFS", "/opt/lvtoj-vps-rootfs").strip()
BWRAP_BIN = os.getenv("VPS_BWRAP_BIN", shutil.which("bwrap") or "/usr/bin/bwrap").strip()
REQUIRE_CGROUP = os.getenv("VPS_REQUIRE_CGROUP", "true").strip().lower() in ("1", "true", "yes")

MAX_CONCURRENT_JOBS = max(1, int(os.getenv("VPS_MAX_CONCURRENT_JOBS", "1")))
MAX_QUEUE_SIZE = max(1, int(os.getenv("VPS_MAX_QUEUE_SIZE", "20")))
QUEUE_WAIT_TIMEOUT_SEC = max(5.0, float(os.getenv("VPS_QUEUE_WAIT_TIMEOUT_SEC", "90")))

MAX_RUN_MEMORY_MB = max(64, int(os.getenv("VPS_MAX_RUN_MEMORY_MB", "256")))
COMPILE_MEMORY_MB = max(128, int(os.getenv("VPS_COMPILE_MEMORY_MB", "352")))
COMPILE_TIMEOUT_SEC = max(5.0, float(os.getenv("VPS_COMPILE_TIMEOUT_SEC", "15")))
CPU_QUOTA_PCT = max(10, min(95, int(os.getenv("VPS_CPU_QUOTA_PCT", "70"))))
PIDS_LIMIT_COMPILE = max(16, int(os.getenv("VPS_PIDS_LIMIT_COMPILE", "64")))
PIDS_LIMIT_RUN = max(4, int(os.getenv("VPS_PIDS_LIMIT_RUN", "16")))
FSIZE_LIMIT_COMPILE_BYTES = 64 * 1024 * 1024
FSIZE_LIMIT_RUN_BYTES = 16 * 1024 * 1024
TMPFS_COMPILE_BYTES = 32 * 1024 * 1024
TMPFS_RUN_BYTES = 16 * 1024 * 1024

MAX_STDOUT_BYTES = 65536
MAX_STDERR_BYTES = 16384
MAX_JUDGE_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_TIME_LIMIT_MS = 15000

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


# ---- Schemas (exact match with home Docker Judge Worker) ----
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


class PlaygroundRunRequest(BaseModel):
    language: str
    source_code: str
    stdin: str = ""
    filename: Optional[str] = None
    extra_files: Optional[Dict[str, str]] = None
    time_limit_ms: int = Field(default=2000, ge=200, le=5000)
    memory_limit_mb: int = Field(default=256, ge=64, le=512)


# ---- Strict Bounded FIFO Queue ----
class QueueFullError(Exception):
    pass


class QueueTimeoutError(Exception):
    pass


class JobQueueManager:
    """Limits concurrent judging jobs and queues excess requests in strict FIFO order."""

    def __init__(self, max_concurrent: int = 1, max_queue_size: int = 20):
        self.max_concurrent = max(1, max_concurrent)
        self.max_queue_size = max(1, max_queue_size)
        self._lock = threading.Lock()
        self._active = 0
        self._waiters: collections.deque[Tuple[threading.Event, List[bool]]] = collections.deque()

    def acquire(self, timeout: float) -> None:
        with self._lock:
            if self._active < self.max_concurrent and not self._waiters:
                self._active += 1
                return
            if len(self._waiters) >= self.max_queue_size:
                raise QueueFullError("VPS judge queue is full")
            evt = threading.Event()
            granted = [False]
            entry = (evt, granted)
            self._waiters.append(entry)

        signaled = evt.wait(timeout=timeout)
        with self._lock:
            if granted[0]:
                return
            try:
                self._waiters.remove(entry)
            except ValueError:
                pass
            if granted[0]:
                # Slot was transferred right as wait timed out; release it cleanly.
                self._release_locked()
            raise QueueTimeoutError("Timed out waiting in VPS judge queue")

    def _release_locked(self) -> None:
        while self._waiters:
            evt, granted = self._waiters.popleft()
            granted[0] = True
            evt.set()
            return
        self._active = max(0, self._active - 1)

    def release(self) -> None:
        with self._lock:
            self._release_locked()

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {
                "active_jobs": self._active,
                "queued_jobs": len(self._waiters),
                "max_concurrent_jobs": self.max_concurrent,
                "max_queue_size": self.max_queue_size,
            }


job_queue = JobQueueManager(max_concurrent=MAX_CONCURRENT_JOBS, max_queue_size=MAX_QUEUE_SIZE)


# ---- Linux cgroups v2 Subtree Manager ----
class CgroupV2Manager:
    """Manages per-execution cgroups v2 inside a systemd-delegated cgroup subtree."""

    def __init__(self) -> None:
        self.root: Optional[str] = None
        self.ready: bool = False
        self.error: str = ""
        self._lock = threading.Lock()
        self._init()

    def _init(self) -> None:
        try:
            rel_path = None
            with open("/proc/self/cgroup", "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("0::"):
                        rel_path = line[3:].strip()
                        break
            if not rel_path or rel_path == "/":
                self.error = "No delegated cgroup v2 path found in /proc/self/cgroup"
                return

            cg_root = os.path.join("/sys/fs/cgroup", rel_path.lstrip("/"))
            if not os.path.isdir(cg_root):
                self.error = f"Cgroup directory does not exist: {cg_root}"
                return

            # If already inside .../worker (e.g., reload), use parent as root
            if os.path.basename(cg_root) == "worker":
                cg_root = os.path.dirname(cg_root)

            worker_cg = os.path.join(cg_root, "worker")
            os.makedirs(worker_cg, exist_ok=True)
            with open(os.path.join(worker_cg, "cgroup.procs"), "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))

            # Enable cpu, memory, pids controllers for child job cgroups
            sub_ctrl = os.path.join(cg_root, "cgroup.subtree_control")
            with open(sub_ctrl, "w", encoding="utf-8") as f:
                f.write("+cpu +memory +pids")

            self.root = cg_root
            self.ready = True
            self.error = ""
        except Exception as e:
            self.root = None
            self.ready = False
            self.error = str(e)

    def create_job_cgroup(
        self,
        *,
        memory_mb: int,
        pids_max: int,
        cpu_quota_pct: int,
    ) -> str:
        if not self.ready or not self.root:
            raise RuntimeError(f"cgroup v2 isolation not ready: {self.error}")

        job_cg = os.path.join(self.root, f"job_{uuid.uuid4().hex[:12]}")
        os.makedirs(job_cg, exist_ok=False)
        try:
            mem_bytes = max(32, memory_mb) * 1024 * 1024
            with open(os.path.join(job_cg, "memory.max"), "w", encoding="utf-8") as f:
                f.write(str(mem_bytes))
            swap_path = os.path.join(job_cg, "memory.swap.max")
            if os.path.exists(swap_path):
                with open(swap_path, "w", encoding="utf-8") as f:
                    f.write("0")
            with open(os.path.join(job_cg, "pids.max"), "w", encoding="utf-8") as f:
                f.write(str(max(4, pids_max)))
            quota_us = max(10000, min(95000, int(cpu_quota_pct) * 1000))
            with open(os.path.join(job_cg, "cpu.max"), "w", encoding="utf-8") as f:
                f.write(f"{quota_us} 100000")
            return job_cg
        except Exception:
            self.cleanup_job_cgroup(job_cg)
            raise

    def kill_job_cgroup(self, job_cg: Optional[str]) -> None:
        if not job_cg or not os.path.isdir(job_cg):
            return
        kill_file = os.path.join(job_cg, "cgroup.kill")
        try:
            if os.path.exists(kill_file):
                with open(kill_file, "w", encoding="utf-8") as f:
                    f.write("1")
                return
        except Exception:
            pass
        # Fallback: kill every PID in cgroup.procs
        procs_file = os.path.join(job_cg, "cgroup.procs")
        try:
            with open(procs_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.isdigit():
                        try:
                            os.kill(int(line), 9)
                        except OSError:
                            pass
        except Exception:
            pass

    def read_stats(self, job_cg: Optional[str]) -> Tuple[Optional[int], bool]:
        """Return (memory_peak_kb, oom_killed)."""
        if not job_cg or not os.path.isdir(job_cg):
            return None, False
        peak_kb: Optional[int] = None
        oom_killed = False
        try:
            peak_path = os.path.join(job_cg, "memory.peak")
            if os.path.exists(peak_path):
                with open(peak_path, "r", encoding="utf-8") as f:
                    peak_bytes = int(f.read().strip())
                peak_kb = max(0, peak_bytes // 1024)
        except Exception:
            pass
        try:
            events_path = os.path.join(job_cg, "memory.events")
            if os.path.exists(events_path):
                with open(events_path, "r", encoding="utf-8") as f:
                    for line in f:
                        parts = line.strip().split()
                        if len(parts) == 2 and parts[0] in ("oom_kill", "oom_group_kill"):
                            if int(parts[1]) > 0:
                                oom_killed = True
        except Exception:
            pass
        return peak_kb, oom_killed

    def cleanup_job_cgroup(self, job_cg: Optional[str]) -> None:
        if not job_cg:
            return
        self.kill_job_cgroup(job_cg)
        for _ in range(10):
            try:
                os.rmdir(job_cg)
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.02)


cgroup_mgr = CgroupV2Manager()


def _check_sandbox_health() -> Tuple[bool, str]:
    if not BWRAP_BIN or not os.path.isfile(BWRAP_BIN) or not os.access(BWRAP_BIN, os.X_OK):
        return False, f"bubblewrap binary not found or not executable: {BWRAP_BIN}"
    if not SANDBOX_ROOTFS or not os.path.isdir(SANDBOX_ROOTFS):
        return False, f"sandbox rootfs missing: {SANDBOX_ROOTFS}"
    gxx = os.path.join(SANDBOX_ROOTFS, "usr", "bin", "g++")
    py3 = os.path.join(SANDBOX_ROOTFS, "usr", "bin", "python3")
    if not os.path.isfile(gxx) or not os.path.isfile(py3):
        return False, f"sandbox rootfs missing compilers (g++/python3) in {SANDBOX_ROOTFS}"
    if REQUIRE_CGROUP and not cgroup_mgr.ready:
        return False, f"cgroup v2 delegation unavailable: {cgroup_mgr.error}"
    return True, "ok"


def _require_sandbox_ready() -> None:
    ok, reason = _check_sandbox_health()
    if not ok:
        raise HTTPException(
            503,
            detail={
                "code": "SANDBOX_UNAVAILABLE",
                "message": f"VPS sandbox is not ready; refusing unsafe host execution ({reason}).",
            },
        )


def _build_bwrap_cmd(
    *,
    work_dir: str,
    inner_cmd: List[str],
    tmpfs_bytes: int,
    ro_binds: Optional[List[Tuple[str, str]]] = None,
) -> List[str]:
    cmd = [
        BWRAP_BIN,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop", "ALL",
        "--ro-bind", SANDBOX_ROOTFS, "/",
        "--proc", "/proc",
        "--dev", "/dev",
        "--size", str(tmpfs_bytes),
        "--tmpfs", "/tmp",
        "--bind", work_dir, "/work",
    ]
    for host_src, sandbox_dst in (ro_binds or []):
        cmd.extend(["--ro-bind", host_src, sandbox_dst])
    cmd.extend([
        "--chdir", "/work",
        "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "HOME", "/work",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--",
        *inner_cmd,
    ])
    return cmd


def _run_in_sandbox(
    *,
    work_dir: str,
    inner_cmd: List[str],
    stdin_bytes: bytes = b"",
    timeout_sec: float = 2.0,
    memory_mb: int = 256,
    pids_max: int = 16,
    fsize_bytes: int = FSIZE_LIMIT_RUN_BYTES,
    nofile_limit: int = 64,
    tmpfs_bytes: int = TMPFS_RUN_BYTES,
    max_stdout: int = MAX_JUDGE_OUTPUT_BYTES,
    max_stderr: int = MAX_STDERR_BYTES,
    ro_binds: Optional[List[Tuple[str, str]]] = None,
) -> Dict[str, Any]:
    """Execute a command strictly inside bwrap + cgroups v2 + rlimits."""
    _require_sandbox_ready()

    job_cg: Optional[str] = None
    if cgroup_mgr.ready:
        job_cg = cgroup_mgr.create_job_cgroup(
            memory_mb=memory_mb,
            pids_max=pids_max,
            cpu_quota_pct=CPU_QUOTA_PCT,
        )

    bwrap_cmd = _build_bwrap_cmd(
        work_dir=work_dir,
        inner_cmd=inner_cmd,
        tmpfs_bytes=tmpfs_bytes,
        ro_binds=ro_binds,
    )
    cpu_rlimit_sec = max(2, int(math.ceil(timeout_sec)) + 2)

    def _preexec() -> None:
        if job_cg:
            with open(os.path.join(job_cg, "cgroup.procs"), "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_bytes, fsize_bytes))
        except Exception:
            pass
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (nofile_limit, nofile_limit))
        except Exception:
            pass
        try:
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except Exception:
            pass
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_rlimit_sec, cpu_rlimit_sec))
        except Exception:
            pass

    timed_out = False
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        bwrap_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
        preexec_fn=_preexec,
    )

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        cgroup_mgr.kill_job_cgroup(job_cg)
        try:
            proc.kill()
        except Exception:
            pass

    timer = threading.Timer(timeout_sec, _on_timeout)
    timer.start()

    stdout_buf: List[bytes] = []
    stderr_buf: List[bytes] = []
    stdout_trunc = [False]
    stderr_trunc = [False]

    def _drain(stream, limit: int, sink: List[bytes], trunc_flag: List[bool]) -> None:
        if not stream:
            return
        try:
            data = stream.read(limit + 1)
            if len(data) > limit:
                trunc_flag[0] = True
                data = data[:limit]
            sink.append(data)
            # Drain remaining output without buffering to avoid blocking child or OOMing worker
            while stream.read(8192):
                trunc_flag[0] = True
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, max_stdout, stdout_buf, stdout_trunc), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, max_stderr, stderr_buf, stderr_trunc), daemon=True)
    t_out.start()
    t_err.start()

    exit_code: Optional[int] = None
    rusage_rss_kb: Optional[int] = None
    try:
        if proc.stdin:
            try:
                if stdin_bytes:
                    proc.stdin.write(stdin_bytes)
                proc.stdin.close()
            except BrokenPipeError:
                pass
        _, raw_status, rusage = os.wait4(proc.pid, 0)
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        if rusage and getattr(rusage, "ru_maxrss", 0) > 0:
            rusage_rss_kb = int(rusage.ru_maxrss)
        if os.WIFEXITED(raw_status):
            exit_code = os.WEXITSTATUS(raw_status)
        elif os.WIFSIGNALED(raw_status):
            exit_code = -os.WTERMSIG(raw_status)
        cgroup_mgr.kill_job_cgroup(job_cg)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        cg_peak_kb, oom_killed = cgroup_mgr.read_stats(job_cg)
    finally:
        timer.cancel()
        cgroup_mgr.cleanup_job_cgroup(job_cg)

    memory_kb = cg_peak_kb if cg_peak_kb is not None else rusage_rss_kb
    return {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "oom_killed": oom_killed,
        "elapsed_ms": elapsed_ms,
        "memory_kb": memory_kb,
        "stdout": stdout_buf[0] if stdout_buf else b"",
        "stderr": stderr_buf[0] if stderr_buf else b"",
        "stdout_truncated": stdout_trunc[0],
        "stderr_truncated": stderr_trunc[0],
    }


_COMPILER_VERSIONS: Optional[Dict[str, str]] = None


def _get_compiler_versions() -> Dict[str, str]:
    global _COMPILER_VERSIONS
    if _COMPILER_VERSIONS is not None:
        return _COMPILER_VERSIONS
    ok, _ = _check_sandbox_health()
    if not ok:
        return {}
    gxx_ver = "g++"
    py_ver = "Python 3"
    probe_dir = tempfile.mkdtemp(prefix="lvtoj_vps_probe_")
    try:
        r1 = _run_in_sandbox(
            work_dir=probe_dir,
            inner_cmd=["/usr/bin/g++", "--version"],
            timeout_sec=5.0,
            memory_mb=128,
            pids_max=16,
            max_stdout=4096,
            max_stderr=4096,
        )
        out1 = r1["stdout"].decode("utf-8", errors="replace").strip()
        if r1["exit_code"] == 0 and out1:
            gxx_ver = out1.splitlines()[0]
    except Exception:
        pass
    try:
        r2 = _run_in_sandbox(
            work_dir=probe_dir,
            inner_cmd=["/usr/bin/python3", "--version"],
            timeout_sec=5.0,
            memory_mb=128,
            pids_max=16,
            max_stdout=4096,
            max_stderr=4096,
        )
        out2 = r2["stdout"].decode("utf-8", errors="replace").strip()
        if r2["exit_code"] == 0 and out2:
            py_ver = out2.splitlines()[0]
    except Exception:
        pass
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)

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


def _verify_token(x_judge_token: Optional[str]) -> None:
    if VPS_JUDGE_TOKEN:
        if not x_judge_token or not hmac.compare_digest(x_judge_token, VPS_JUDGE_TOKEN):
            raise HTTPException(401, "Invalid judge token")


def _normalize_output(s: str) -> List[str]:
    lines = [line.rstrip() for line in (s or "").replace("\r\n", "\n").split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return lines


def _sanitize_io_slug(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(raw).strip())
    return cleaned.upper() or None


def _is_mle(res: Dict[str, Any], effective_mem_mb: int, stderr_text: str) -> bool:
    if res.get("oom_killed"):
        return True
    lower_err = (stderr_text or "").lower()
    if "std::bad_alloc" in lower_err or "memoryerror" in lower_err:
        return True
    mem_kb = res.get("memory_kb")
    if mem_kb is not None and mem_kb >= effective_mem_mb * 1024 * 0.94:
        return True
    return False


@app.get("/health")
async def health():
    """Instant non-blocking health endpoint reporting sandbox status and queue depth."""
    ok, reason = _check_sandbox_health()
    q = job_queue.stats()
    return {
        "status": "ok" if ok else "degraded",
        "worker": "vps-sandbox-judge",
        "sandbox": "bubblewrap+cgroupv2",
        "sandbox_ready": ok,
        "sandbox_detail": reason,
        "languages": sorted(SUPPORTED_LANGUAGES),
        "compiler_versions": _get_compiler_versions() if ok else {},
        "compiler_notes": {
            "gxx_family": "GCC 14.2 (Debian Trixie)",
            "cpp26_experimental": True,
            "missing_cpp26_headers": ["<flat_map>", "<mdspan>", "<inplace_vector>", "<debugging>", "<linalg>"],
            "note": "GCC 14.2 supports -std=c++26 and static linking (-static), but experimental C++26 library headers added in GCC 15/16 are unavailable.",
        },
        "active_jobs": q["active_jobs"],
        "queued_jobs": q["queued_jobs"],
        "max_concurrent_jobs": q["max_concurrent_jobs"],
        "max_queue_size": q["max_queue_size"],
        "limits": {
            "max_run_memory_mb": MAX_RUN_MEMORY_MB,
            "compile_memory_mb": COMPILE_MEMORY_MB,
            "cpu_quota_pct": CPU_QUOTA_PCT,
            "pids_limit_run": PIDS_LIMIT_RUN,
            "pids_limit_compile": PIDS_LIMIT_COMPILE,
            "network": "disabled",
        },
    }


def _acquire_slot_or_503() -> None:
    try:
        job_queue.acquire(timeout=QUEUE_WAIT_TIMEOUT_SEC)
    except QueueFullError:
        raise HTTPException(
            503,
            detail={
                "code": "VPS_JUDGE_QUEUE_FULL",
                "message": "Máy chủ chấm bài VPS đang quá tải (hàng đợi đầy). Vui lòng thử lại sau ít giây.",
            },
        )
    except QueueTimeoutError:
        raise HTTPException(
            503,
            detail={
                "code": "VPS_JUDGE_QUEUE_TIMEOUT",
                "message": "Hết thời gian chờ trong hàng đợi chấm bài VPS. Vui lòng thử lại.",
            },
        )


@app.post("/judge")
def run_judge(body: JudgeRequest, x_judge_token: Optional[str] = Header(default=None)):
    _verify_token(x_judge_token)
    _require_sandbox_ready()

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

    _acquire_slot_or_503()
    workdir = tempfile.mkdtemp(prefix="lvtoj_vps_judge_")
    try:
        requested_mem_mb = int(body.memory_limit_mb or MAX_RUN_MEMORY_MB)
        effective_mem_mb = max(64, min(requested_mem_mb, MAX_RUN_MEMORY_MB))
        memory_capped = requested_mem_mb > effective_mem_mb
        clamped_tl_ms = max(200, min(int(body.time_limit_ms or 1000), MAX_TIME_LIMIT_MS))

        if body.language in CPP_STANDARDS:
            compile_dir = tempfile.mkdtemp(dir=workdir, prefix="compile_")
            prog_dir = tempfile.mkdtemp(dir=workdir, prefix="prog_")
            src_path = os.path.join(compile_dir, "main.cpp")
            bin_path = os.path.join(compile_dir, "main")
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(body.source_code)

            comp_cmd = [
                "/usr/bin/g++",
                "-O2",
                CPP_STANDARDS[body.language],
                *CPP_EXTRA_FLAGS.get(body.language, []),
                "-pipe",
                "/work/main.cpp",
                "-o",
                "/work/main",
            ]
            comp = _run_in_sandbox(
                work_dir=compile_dir,
                inner_cmd=comp_cmd,
                timeout_sec=COMPILE_TIMEOUT_SEC,
                memory_mb=COMPILE_MEMORY_MB,
                pids_max=PIDS_LIMIT_COMPILE,
                fsize_bytes=FSIZE_LIMIT_COMPILE_BYTES,
                nofile_limit=256,
                tmpfs_bytes=TMPFS_COMPILE_BYTES,
                max_stdout=MAX_STDERR_BYTES,
                max_stderr=MAX_STDERR_BYTES,
            )
            if comp["timed_out"] or comp["oom_killed"] or comp["exit_code"] != 0 or not os.path.isfile(bin_path):
                err_msg = (
                    comp["stderr"].decode("utf-8", errors="replace")
                    or comp["stdout"].decode("utf-8", errors="replace")
                    or ("Compilation timed out" if comp["timed_out"] else "Compilation error")
                )[:4000]
                return {
                    "verdict": "CE",
                    "execution_time_ms": 0,
                    "passed_tests": 0,
                    "total_tests": len(body.test_cases),
                    "compile_output": err_msg,
                    "test_results": [],
                }
            shutil.move(bin_path, os.path.join(prog_dir, "main"))
            shutil.rmtree(compile_dir, ignore_errors=True)
            ro_prog = [(prog_dir, "/prog")]
            run_cmd = ["/prog/main"]
            timeout_sec = max(0.2, clamped_tl_ms / 1000.0)
        else:
            prog_dir = tempfile.mkdtemp(dir=workdir, prefix="prog_")
            src_path = os.path.join(prog_dir, "main.py")
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(body.source_code)
            ro_prog = [(prog_dir, "/prog")]
            run_cmd = ["/usr/bin/python3", "/prog/main.py"]
            timeout_sec = max(0.5, (clamped_tl_ms * 2.0) / 1000.0)

        io_slug = _sanitize_io_slug(body.io_filename)
        passed = 0
        max_time_ms = 0
        overall_verdict = "AC"
        test_results = []

        for idx, tc in enumerate(body.test_cases):
            run_dir = tempfile.mkdtemp(dir=workdir, prefix=f"t{idx}_")
            try:
                out_names: List[str] = []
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

                res = _run_in_sandbox(
                    work_dir=run_dir,
                    inner_cmd=run_cmd,
                    stdin_bytes=(tc.input_data or "").encode("utf-8"),
                    timeout_sec=timeout_sec,
                    memory_mb=effective_mem_mb,
                    pids_max=PIDS_LIMIT_RUN,
                    fsize_bytes=FSIZE_LIMIT_RUN_BYTES,
                    nofile_limit=64,
                    tmpfs_bytes=TMPFS_RUN_BYTES,
                    max_stdout=MAX_JUDGE_OUTPUT_BYTES,
                    max_stderr=MAX_STDERR_BYTES,
                    ro_binds=ro_prog,
                )

                elapsed_ms = int(timeout_sec * 1000) if res["timed_out"] else int(res["elapsed_ms"])
                max_time_ms = max(max_time_ms, elapsed_ms)
                err_text = res["stderr"].decode("utf-8", errors="replace")
                actual_out = ""

                if res["timed_out"]:
                    verdict = "TLE"
                    err_out = ""
                elif res["exit_code"] != 0:
                    if _is_mle(res, effective_mem_mb, err_text):
                        verdict = "MLE"
                    else:
                        verdict = "RTE"
                    err_out = err_text[:500]
                else:
                    found_out_file = False
                    for fname in out_names:
                        fpath = os.path.join(run_dir, fname)
                        if os.path.isfile(fpath) and not os.path.islink(fpath):
                            with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                                content = f.read(MAX_JUDGE_OUTPUT_BYTES)
                            if content or not found_out_file:
                                actual_out = content
                                found_out_file = True
                            if content:
                                break
                    if not found_out_file or (not actual_out and res["stdout"]):
                        actual_out = res["stdout"].decode("utf-8", errors="replace")

                    if _normalize_output(actual_out) == _normalize_output(tc.expected_output):
                        verdict = "AC"
                        passed += 1
                    else:
                        verdict = "WA"
                    err_out = ""

                if verdict != "AC" and overall_verdict == "AC":
                    overall_verdict = verdict

                test_results.append({
                    "index": idx + 1,
                    "verdict": verdict,
                    "time_ms": elapsed_ms,
                    "output": actual_out[:2000],
                    "stderr": err_out,
                })
            finally:
                shutil.rmtree(run_dir, ignore_errors=True)

        infra_cap_hit = memory_capped and any(tr.get("verdict") == "MLE" for tr in test_results)
        return {
            "verdict": overall_verdict,
            "execution_time_ms": max_time_ms,
            "passed_tests": passed,
            "total_tests": len(body.test_cases),
            "compile_output": "",
            "test_results": test_results,
            "effective_memory_limit_mb": effective_mem_mb,
            "requested_memory_limit_mb": requested_mem_mb,
            "memory_capped": memory_capped,
            "infrastructure_memory_cap_hit": infra_cap_hit,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        job_queue.release()


@app.post("/run")
def run_playground(body: PlaygroundRunRequest, x_judge_token: Optional[str] = Header(default=None)):
    """Execute arbitrary code with custom stdin inside the isolated VPS sandbox."""
    _verify_token(x_judge_token)
    _require_sandbox_ready()

    if body.language not in SUPPORTED_LANGUAGES:
        raise HTTPException(400, f"Unsupported language: {body.language}")

    versions = _get_compiler_versions()
    compiler_version = versions.get(body.language, body.language)

    _acquire_slot_or_503()
    workdir = tempfile.mkdtemp(prefix="lvtoj_vps_play_")
    try:
        effective_mem_mb = max(64, min(int(body.memory_limit_mb or MAX_RUN_MEMORY_MB), MAX_RUN_MEMORY_MB))
        safe_extra: Dict[str, str] = {}
        for raw_name, raw_content in (body.extra_files or {}).items():
            base = os.path.basename(str(raw_name or "").strip())
            if not base or base in (".", "..") or "/" in base or "\\" in base:
                continue
            safe_extra[base] = str(raw_content or "")

        raw_fname = os.path.basename(str(body.filename or "").strip())
        compile_output = ""
        if body.language in CPP_STANDARDS:
            compile_dir = tempfile.mkdtemp(dir=workdir, prefix="compile_")
            prog_dir = tempfile.mkdtemp(dir=workdir, prefix="prog_")
            for base, content in safe_extra.items():
                with open(os.path.join(compile_dir, base), "w", encoding="utf-8") as ef:
                    ef.write(content)
            src_name = raw_fname if raw_fname.endswith((".cpp", ".cc", ".cxx", ".c")) else "main.cpp"
            src_path = os.path.join(compile_dir, src_name)
            bin_path = os.path.join(compile_dir, "main")
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(body.source_code)

            comp = _run_in_sandbox(
                work_dir=compile_dir,
                inner_cmd=[
                    "/usr/bin/g++",
                    "-O2",
                    CPP_STANDARDS[body.language],
                    *CPP_EXTRA_FLAGS.get(body.language, []),
                    "-pipe",
                    f"/work/{src_name}",
                    "-o",
                    "/work/main",
                ],
                timeout_sec=COMPILE_TIMEOUT_SEC,
                memory_mb=COMPILE_MEMORY_MB,
                pids_max=PIDS_LIMIT_COMPILE,
                fsize_bytes=FSIZE_LIMIT_COMPILE_BYTES,
                nofile_limit=256,
                tmpfs_bytes=TMPFS_COMPILE_BYTES,
                max_stdout=MAX_STDERR_BYTES,
                max_stderr=MAX_STDERR_BYTES,
            )
            compile_output = (
                comp["stderr"].decode("utf-8", errors="replace")
                or comp["stdout"].decode("utf-8", errors="replace")
            )[:MAX_STDERR_BYTES]
            if comp["timed_out"] or comp["oom_killed"] or comp["exit_code"] != 0 or not os.path.isfile(bin_path):
                return {
                    "status": "CE",
                    "exit_code": comp["exit_code"],
                    "stdout": "",
                    "stderr": "",
                    "stdout_truncated": False,
                    "stderr_truncated": False,
                    "compile_output": compile_output or "Compilation error",
                    "execution_time_ms": 0,
                    "memory_kb": None,
                    "compiler_version": compiler_version,
                }
            shutil.move(bin_path, os.path.join(prog_dir, "main"))
            shutil.rmtree(compile_dir, ignore_errors=True)
            ro_prog = [(prog_dir, "/prog")]
            run_cmd = ["/prog/main"]
            timeout_sec = max(0.2, min(body.time_limit_ms, 5000) / 1000.0)
        else:
            prog_dir = tempfile.mkdtemp(dir=workdir, prefix="prog_")
            src_name = raw_fname if raw_fname.endswith(".py") else "main.py"
            src_path = os.path.join(prog_dir, src_name)
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(body.source_code)
            ro_prog = [(prog_dir, "/prog")]
            run_cmd = ["/usr/bin/python3", f"/prog/{src_name}"]
            timeout_sec = max(0.5, (min(body.time_limit_ms, 5000) * 2.0) / 1000.0)

        run_dir = tempfile.mkdtemp(dir=workdir, prefix="run_")
        for base, content in safe_extra.items():
            with open(os.path.join(run_dir, base), "w", encoding="utf-8") as ef:
                ef.write(content)

        res = _run_in_sandbox(
            work_dir=run_dir,
            inner_cmd=run_cmd,
            stdin_bytes=(body.stdin or "").encode("utf-8"),
            timeout_sec=timeout_sec,
            memory_mb=effective_mem_mb,
            pids_max=PIDS_LIMIT_RUN,
            fsize_bytes=FSIZE_LIMIT_RUN_BYTES,
            nofile_limit=64,
            tmpfs_bytes=TMPFS_RUN_BYTES,
            max_stdout=MAX_STDOUT_BYTES,
            max_stderr=MAX_STDERR_BYTES,
            ro_binds=ro_prog,
        )

        stdout_text = res["stdout"].decode("utf-8", errors="replace")
        stderr_text = res["stderr"].decode("utf-8", errors="replace")
        exit_code = res["exit_code"]
        if res["timed_out"]:
            status = "TLE"
            exit_code = None
        elif exit_code != 0:
            status = "MLE" if _is_mle(res, effective_mem_mb, stderr_text) else "RE"
        else:
            status = "OK"

        return {
            "status": status,
            "exit_code": exit_code,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "stdout_truncated": res["stdout_truncated"],
            "stderr_truncated": res["stderr_truncated"],
            "compile_output": compile_output,
            "execution_time_ms": int(res["elapsed_ms"]),
            "memory_kb": res["memory_kb"],
            "compiler_version": compiler_version,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        job_queue.release()
