"""Centralized programming language registry for LVTOJ backend."""

from __future__ import annotations

import json
import time
import urllib.request
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional

from . import config


@dataclass(frozen=True)
class LanguageSpec:
    id: str
    display_name: str
    extension: str
    mode: str  # "compiled" | "interpreted" | "output_only" | "text" | "scratch"
    compiler: Optional[str] = None
    flags: tuple[str, ...] = ()
    time_multiplier: float = 1.0
    memory_limit_mode: str = "rlimit_as"
    monaco: str = "plaintext"
    executable: bool = True
    themis_io: bool = False
    notes: str = ""


LANGUAGE_REGISTRY: List[LanguageSpec] = [
    LanguageSpec("c", "C", ".c", "compiled", "gcc", ("-O2", "-pipe", "-lm"), 1.0, "rlimit_as", "c"),
    LanguageSpec("cpp_themis", "C++ (Themis)", ".cpp", "compiled", "g++", ("-O2", "-std=c++17", "-pipe", "-lm"), 1.0, "rlimit_as", "cpp", True, True, "Themis C++17 convention supporting standard I/O and <CODE>.INP/<CODE>.OUT."),
    LanguageSpec("cpp03", "C++03", ".cpp", "compiled", "g++", ("-O2", "-std=c++03", "-pipe"), 1.0, "rlimit_as", "cpp"),
    LanguageSpec("cpp11", "C++11", ".cpp", "compiled", "g++", ("-O2", "-std=c++11", "-pipe"), 1.0, "rlimit_as", "cpp"),
    LanguageSpec("cpp14", "C++14", ".cpp", "compiled", "g++", ("-O2", "-std=c++14", "-pipe"), 1.0, "rlimit_as", "cpp"),
    LanguageSpec("cpp17", "C++17", ".cpp", "compiled", "g++", ("-O2", "-std=c++17", "-pipe"), 1.0, "rlimit_as", "cpp", True, True),
    LanguageSpec("cpp20", "C++20", ".cpp", "compiled", "g++", ("-O2", "-std=c++20", "-pipe"), 1.0, "rlimit_as", "cpp"),
    LanguageSpec("c11", "C11", ".c", "compiled", "gcc", ("-O2", "-std=c11", "-pipe", "-lm"), 1.0, "rlimit_as", "c"),
    LanguageSpec("go", "Go", ".go", "compiled", "go", ("build",), 1.5, "env_mem", "go"),
    LanguageSpec("java25", "Java 25", ".java", "compiled", "java25", ("-encoding", "UTF-8"), 2.0, "jvm", "java"),
    LanguageSpec("java8", "Java 8", ".java", "compiled", "java8", ("-encoding", "UTF-8"), 2.0, "jvm", "java"),
    LanguageSpec("kotlin", "Kotlin", ".kt", "compiled", "kotlinc", ("-include-runtime",), 2.0, "jvm", "kotlin"),
    LanguageSpec("output_only", "Output Only", ".txt", "output_only", None, (), 1.0, "none", "plaintext", False, False, "Direct output comparison against expected test case output without compilation."),
    LanguageSpec("pascal", "Pascal", ".pas", "compiled", "fpc", ("-O2", "-Mobjfpc", "-Sh"), 1.0, "rlimit_as", "pascal"),
    LanguageSpec("pascal_themis", "Pascal (Themis)", ".pas", "compiled", "fpc", ("-O2", "-Mtp", "-Sg"), 1.0, "rlimit_as", "pascal", True, True, "Free Pascal in Turbo Pascal (-Mtp -Sg) compatibility mode for Themis."),
    LanguageSpec("pypy2", "PyPy 2", ".py", "interpreted", "pypy2", (), 2.0, "env_mem", "python"),
    LanguageSpec("pypy3", "PyPy 3", ".py", "interpreted", "pypy3", (), 2.0, "env_mem", "python"),
    LanguageSpec("python2", "Python 2", ".py", "interpreted", "python2", ("-B",), 2.5, "rlimit_as", "python"),
    LanguageSpec("python3", "Python 3", ".py", "interpreted", "python3", ("-B",), 2.0, "rlimit_as", "python"),
    LanguageSpec("rust", "Rust", ".rs", "compiled", "rustc", ("-O",), 1.0, "rlimit_as", "rust"),
    LanguageSpec("scratch", "Scratch", ".sb3", "scratch", None, (), 1.0, "none", "json", False, False, "Scratch .sb3/project.json format; headless GUI VM execution is not available in Docker sandbox."),
    LanguageSpec("text", "TEXT", ".txt", "text", None, (), 1.0, "none", "plaintext", False, False, "Non-executable plain-text submission stored for manual review."),
]

LANGUAGE_MAP: Dict[str, LanguageSpec] = {lang.id: lang for lang in LANGUAGE_REGISTRY}
ALL_LANGUAGE_IDS: tuple[str, ...] = tuple(lang.id for lang in LANGUAGE_REGISTRY)

_JUDGE_CACHE: Dict[str, object] = {"ts": 0.0, "data": None}


def _fetch_judge_languages() -> Optional[Dict[str, Dict]]:
    now = time.time()
    if _JUDGE_CACHE["data"] is not None and (now - float(_JUDGE_CACHE["ts"])) < 30.0:
        return _JUDGE_CACHE["data"]  # type: ignore[return-value]

    if not config.JUDGE_SERVER_URL:
        return None
    try:
        req = urllib.request.Request(f"{config.JUDGE_SERVER_URL}/languages", method="GET")
        with urllib.request.urlopen(req, timeout=3) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        by_id = {item["id"]: item for item in payload.get("languages", []) if "id" in item}
        _JUDGE_CACHE["ts"] = now
        _JUDGE_CACHE["data"] = by_id
        return by_id
    except Exception:
        return None


def get_languages_with_availability() -> List[Dict]:
    """Return all 22 languages enriched with live judge availability & versions (never faked)."""
    remote = _fetch_judge_languages()
    out: List[Dict] = []
    for spec in LANGUAGE_REGISTRY:
        item = asdict(spec)
        item["flags"] = list(spec.flags)
        if remote is not None and spec.id in remote:
            item["available"] = bool(remote[spec.id].get("available", False))
            item["version"] = remote[spec.id].get("version")
        elif spec.mode in ("output_only", "text"):
            item["available"] = True
            item["version"] = spec.mode
        else:
            item["available"] = False
            item["version"] = None
        out.append(item)
    return out
