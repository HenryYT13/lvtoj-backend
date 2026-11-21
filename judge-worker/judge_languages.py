"""Centralized programming language registry and runtime detector for LVTOJ Judge Worker."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional


@dataclass(frozen=True)
class LanguageSpec:
    id: str
    display_name: str
    extension: str
    mode: str  # "compiled" | "interpreted" | "output_only" | "text" | "scratch"
    compiler: Optional[str] = None
    flags: tuple[str, ...] = ()
    time_multiplier: float = 1.0
    memory_limit_mode: str = "rlimit_as"  # "rlimit_as" | "jvm" | "env_mem" | "none"
    monaco: str = "plaintext"
    executable: bool = True
    themis_io: bool = False
    notes: str = ""


LANGUAGE_REGISTRY: List[LanguageSpec] = [
    LanguageSpec(
        id="c",
        display_name="C",
        extension=".c",
        mode="compiled",
        compiler="gcc",
        flags=("-O2", "-pipe", "-lm"),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="c",
    ),
    LanguageSpec(
        id="cpp_themis",
        display_name="C++ (Themis)",
        extension=".cpp",
        mode="compiled",
        compiler="g++",
        flags=("-O2", "-std=c++17", "-pipe", "-lm"),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="cpp",
        themis_io=True,
        notes="Themis C++17 convention supporting both standard I/O and <CODE>.INP/<CODE>.OUT.",
    ),
    LanguageSpec(
        id="cpp03",
        display_name="C++03",
        extension=".cpp",
        mode="compiled",
        compiler="g++",
        flags=("-O2", "-std=c++03", "-pipe"),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="cpp",
    ),
    LanguageSpec(
        id="cpp11",
        display_name="C++11",
        extension=".cpp",
        mode="compiled",
        compiler="g++",
        flags=("-O2", "-std=c++11", "-pipe"),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="cpp",
    ),
    LanguageSpec(
        id="cpp14",
        display_name="C++14",
        extension=".cpp",
        mode="compiled",
        compiler="g++",
        flags=("-O2", "-std=c++14", "-pipe"),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="cpp",
    ),
    LanguageSpec(
        id="cpp17",
        display_name="C++17",
        extension=".cpp",
        mode="compiled",
        compiler="g++",
        flags=("-O2", "-std=c++17", "-pipe"),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="cpp",
        themis_io=True,
    ),
    LanguageSpec(
        id="cpp20",
        display_name="C++20",
        extension=".cpp",
        mode="compiled",
        compiler="g++",
        flags=("-O2", "-std=c++20", "-pipe"),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="cpp",
    ),
    LanguageSpec(
        id="c11",
        display_name="C11",
        extension=".c",
        mode="compiled",
        compiler="gcc",
        flags=("-O2", "-std=c11", "-pipe", "-lm"),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="c",
    ),
    LanguageSpec(
        id="go",
        display_name="Go",
        extension=".go",
        mode="compiled",
        compiler="go",
        flags=("build",),
        time_multiplier=1.5,
        memory_limit_mode="env_mem",
        monaco="go",
    ),
    LanguageSpec(
        id="java25",
        display_name="Java 25",
        extension=".java",
        mode="compiled",
        compiler="java25",
        flags=("-encoding", "UTF-8"),
        time_multiplier=2.0,
        memory_limit_mode="jvm",
        monaco="java",
    ),
    LanguageSpec(
        id="java8",
        display_name="Java 8",
        extension=".java",
        mode="compiled",
        compiler="java8",
        flags=("-encoding", "UTF-8"),
        time_multiplier=2.0,
        memory_limit_mode="jvm",
        monaco="java",
    ),
    LanguageSpec(
        id="kotlin",
        display_name="Kotlin",
        extension=".kt",
        mode="compiled",
        compiler="kotlinc",
        flags=("-include-runtime",),
        time_multiplier=2.0,
        memory_limit_mode="jvm",
        monaco="kotlin",
    ),
    LanguageSpec(
        id="output_only",
        display_name="Output Only",
        extension=".txt",
        mode="output_only",
        compiler=None,
        flags=(),
        time_multiplier=1.0,
        memory_limit_mode="none",
        monaco="plaintext",
        executable=False,
        notes="Direct output comparison against expected test case output without compilation.",
    ),
    LanguageSpec(
        id="pascal",
        display_name="Pascal",
        extension=".pas",
        mode="compiled",
        compiler="fpc",
        flags=("-O2", "-Mobjfpc", "-Sh"),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="pascal",
    ),
    LanguageSpec(
        id="pascal_themis",
        display_name="Pascal (Themis)",
        extension=".pas",
        mode="compiled",
        compiler="fpc",
        flags=("-O2", "-Mtp", "-Sg"),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="pascal",
        themis_io=True,
        notes="Free Pascal in Turbo Pascal (-Mtp -Sg) compatibility mode for Themis.",
    ),
    LanguageSpec(
        id="pypy2",
        display_name="PyPy 2",
        extension=".py",
        mode="interpreted",
        compiler="pypy2",
        flags=(),
        time_multiplier=2.0,
        memory_limit_mode="env_mem",
        monaco="python",
    ),
    LanguageSpec(
        id="pypy3",
        display_name="PyPy 3",
        extension=".py",
        mode="interpreted",
        compiler="pypy3",
        flags=(),
        time_multiplier=2.0,
        memory_limit_mode="env_mem",
        monaco="python",
    ),
    LanguageSpec(
        id="python2",
        display_name="Python 2",
        extension=".py",
        mode="interpreted",
        compiler="python2",
        flags=("-B",),
        time_multiplier=2.5,
        memory_limit_mode="rlimit_as",
        monaco="python",
    ),
    LanguageSpec(
        id="python3",
        display_name="Python 3",
        extension=".py",
        mode="interpreted",
        compiler="python3",
        flags=("-B",),
        time_multiplier=2.0,
        memory_limit_mode="rlimit_as",
        monaco="python",
    ),
    LanguageSpec(
        id="rust",
        display_name="Rust",
        extension=".rs",
        mode="compiled",
        compiler="rustc",
        flags=("-O",),
        time_multiplier=1.0,
        memory_limit_mode="rlimit_as",
        monaco="rust",
    ),
    LanguageSpec(
        id="scratch",
        display_name="Scratch",
        extension=".sb3",
        mode="scratch",
        compiler=None,
        flags=(),
        time_multiplier=1.0,
        memory_limit_mode="none",
        monaco="json",
        executable=False,
        notes="Scratch .sb3/project.json format; headless GUI VM execution is not available in Docker sandbox.",
    ),
    LanguageSpec(
        id="text",
        display_name="TEXT",
        extension=".txt",
        mode="text",
        compiler=None,
        flags=(),
        time_multiplier=1.0,
        memory_limit_mode="none",
        monaco="plaintext",
        executable=False,
        notes="Non-executable plain-text submission stored for manual review.",
    ),
]

LANGUAGE_MAP: Dict[str, LanguageSpec] = {lang.id: lang for lang in LANGUAGE_REGISTRY}


def _run_version(cmd: List[str]) -> Optional[str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        return out[0].strip() if out else None
    except Exception:
        return None


def resolve_java_toolchain(major: int) -> Optional[Dict[str, str]]:
    """Resolve javac/java paths for a specific Java major version (8 or 25)."""
    env_home = os.getenv(f"JAVA_{major}_HOME", "").strip()
    candidates = [env_home] if env_home else []
    candidates.extend([
        f"/opt/java/jdk{major}",
        f"/usr/lib/jvm/java-{major}-openjdk-amd64",
        f"/usr/lib/jvm/java-{major}-openjdk-arm64",
        f"/usr/lib/jvm/temurin-{major}-jdk-amd64",
        f"/usr/lib/jvm/temurin-{major}-jdk-arm64",
    ])
    for home in candidates:
        if not home:
            continue
        javac = os.path.join(home, "bin", "javac")
        java = os.path.join(home, "bin", "java")
        if os.path.isfile(javac) and os.path.isfile(java):
            ver = _run_version([javac, "-version"])
            return {"javac": javac, "java": java, "version": ver or f"JDK {major}"}

    # Fallback: check default javac on PATH if its major version matches
    sys_javac = shutil.which("javac")
    sys_java = shutil.which("java")
    if sys_javac and sys_java:
        ver = _run_version([sys_javac, "-version"]) or ""
        if (major == 8 and ("1.8." in ver or "javac 8" in ver)) or (major == 25 and "javac 25" in ver):
            return {"javac": sys_javac, "java": sys_java, "version": ver}
    return None


def resolve_binary(spec: LanguageSpec) -> Dict[str, Optional[str]]:
    """Inspect real runtime availability for a language spec without faking."""
    if spec.mode in ("output_only", "text"):
        return {"available": True, "binary": None, "version": spec.mode}
    if spec.mode == "scratch":
        # No headless Scratch VM runtime installed in sandbox
        return {"available": False, "binary": None, "version": None}

    if spec.id == "java8":
        tc = resolve_java_toolchain(8)
        return {"available": bool(tc), "binary": tc["javac"] if tc else None, "version": tc["version"] if tc else None}
    if spec.id == "java25":
        tc = resolve_java_toolchain(25)
        return {"available": bool(tc), "binary": tc["javac"] if tc else None, "version": tc["version"] if tc else None}

    if spec.id == "pypy2":
        for name in ("pypy2", "pypy"):
            path = shutil.which(name)
            if path:
                ver = _run_version([path, "--version"]) or ""
                if "Python 2." in ver or name == "pypy2":
                    return {"available": True, "binary": path, "version": ver or "PyPy 2"}
        return {"available": False, "binary": None, "version": None}

    if spec.id == "python2":
        path = shutil.which("python2")
        if path:
            ver = _run_version([path, "--version"])
            return {"available": True, "binary": path, "version": ver or "Python 2"}
        return {"available": False, "binary": None, "version": None}

    bin_name = spec.compiler
    if not bin_name:
        return {"available": False, "binary": None, "version": None}

    path = shutil.which(bin_name)
    if not path:
        return {"available": False, "binary": None, "version": None}

    ver_flag = "--version"
    if bin_name == "go":
        ver_flag = "version"
    elif bin_name == "fpc":
        ver_flag = "-iV"
    elif bin_name == "kotlinc":
        ver_flag = "-version"
    ver = _run_version([path, ver_flag])
    return {"available": True, "binary": path, "version": ver or bin_name}


def detect_all_languages() -> List[Dict]:
    """Return full metadata + real runtime availability for all 22 languages."""
    out = []
    for spec in LANGUAGE_REGISTRY:
        rt = resolve_binary(spec)
        item = asdict(spec)
        item["flags"] = list(spec.flags)
        item["available"] = bool(rt["available"])
        item["version"] = rt["version"]
        out.append(item)
    return out
