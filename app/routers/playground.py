import json
import urllib.error
import urllib.request

from fastapi import APIRouter, Depends, HTTPException

from .. import config
from ..auth import get_current_user, require_not_temp_locked
from ..discord_notify import format_user_label, notify_discord
from ..models import User
from ..schemas import PlaygroundRunOut, PlaygroundRunRequest

router = APIRouter(prefix="/api/playground", tags=["playground"])

PLAYGROUND_LANGUAGES = [
    {"id": "cpp14", "label": "C++14", "flag": "-std=c++14", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp17", "label": "C++17", "flag": "-std=c++17", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp20", "label": "C++20", "flag": "-std=c++20", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp26", "label": "C++26", "flag": "-std=c++26", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp26_themis", "label": "C++26-Themis", "flag": "-std=c++26 -O2 -s -static -lm", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "python3", "label": "Python 3", "flag": "", "filename": "main.py", "monaco": "python"},
]


@router.get("/languages")
def get_playground_languages():
    """Return supported playground languages and live compiler versions from the Docker Judge Server."""
    versions = {}
    judge_available = False
    if config.JUDGE_SERVER_URL:
        try:
            req = urllib.request.Request(f"{config.JUDGE_SERVER_URL}/health", method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                versions = data.get("compiler_versions") or {}
                judge_available = data.get("status") == "ok"
        except Exception:
            judge_available = False

    return {
        "judge_available": judge_available,
        "languages": [
            {
                **lang,
                "compiler_version": versions.get(lang["id"], ""),
            }
            for lang in PLAYGROUND_LANGUAGES
        ],
    }


@router.post("/run", response_model=PlaygroundRunOut)
def run_playground_code(
    body: PlaygroundRunRequest,
    user: User = Depends(get_current_user),
):
    """Execute arbitrary code with custom stdin on the Docker Judge Server without creating any submission."""
    require_not_temp_locked(user)

    if not config.JUDGE_SERVER_URL:
        raise HTTPException(
            501,
            detail={
                "code": "JUDGE_NOT_CONFIGURED",
                "message": "Máy chủ chấm bài Docker (JUDGE_SERVER_URL) chưa được cấu hình.",
            },
        )

    payload = {
        "language": body.language,
        "source_code": body.source_code,
        "stdin": body.stdin,
        "filename": body.filename,
        "extra_files": body.extra_files or {},
        "time_limit_ms": body.time_limit_ms,
        "memory_limit_mb": body.memory_limit_mb,
    }
    headers = {"Content-Type": "application/json"}
    if config.JUDGE_API_TOKEN:
        headers["X-Judge-Token"] = config.JUDGE_API_TOKEN

    req = urllib.request.Request(
        f"{config.JUDGE_SERVER_URL}/run",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        notify_discord(
            "💻 Chạy Code Playground",
            color=0x06B6D4,
            fields=[
                {"name": "Người dùng", "value": format_user_label(user)},
                {"name": "Ngôn ngữ", "value": body.language},
                {"name": "Trạng thái", "value": str(result.get("verdict") or result.get("status") or "OK")},
                {"name": "Thời gian", "value": f"{int(result.get('execution_time_ms', 0))} ms"},
            ],
        )
        return result
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")
        raise HTTPException(502, f"Lỗi từ Docker Judge Server ({e.code}): {detail or e.reason}")
    except Exception as e:
        raise HTTPException(502, f"Không kết nối được tới Docker Judge Server: {e}")
