import asyncio
import json
import urllib.error
import urllib.request

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from .. import config
from ..auth import get_current_user, get_optional_user, is_user_temp_locked, require_not_temp_locked
from ..database import get_db
from ..discord_notify import format_user_label, notify_discord
from ..judge_pool import (
    call_judge_http,
    get_active_judge_mode,
    get_judge_nodes,
    get_judge_ws_candidates,
    has_active_judge_configured,
    is_vps_judging_mode,
    probe_vps_judge,
)
from ..models import User
from ..schemas import PlaygroundRunOut, PlaygroundRunRequest

router = APIRouter(prefix="/api/playground", tags=["playground"])

PLAYGROUND_LANGUAGES = [
    {"id": "cpp14", "label": "C++14", "flag": "-std=c++14", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp14_themis", "label": "C++14-Themis", "flag": "-std=c++14 -O2 -s -static -lm", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp17", "label": "C++17", "flag": "-std=c++17", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp17_themis", "label": "C++17-Themis", "flag": "-std=c++17 -O2 -s -static -lm", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp20", "label": "C++20", "flag": "-std=c++20", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp20_themis", "label": "C++20-Themis", "flag": "-std=c++20 -O2 -s -static -lm", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp26", "label": "C++26", "flag": "-std=c++26", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "cpp26_themis", "label": "C++26-Themis", "flag": "-std=c++26 -O2 -s -static -lm", "filename": "main.cpp", "monaco": "cpp"},
    {"id": "python3", "label": "Python 3", "flag": "", "filename": "main.py", "monaco": "python"},
]


@router.get("/languages")
def get_playground_languages(db: Session = Depends(get_db)):
    """Return supported playground languages and live compiler versions from the active judge."""
    versions = {}
    judge_available = False
    active_mode = get_active_judge_mode(db)
    if active_mode == "vps":
        vps = probe_vps_judge(timeout=4.0)
        judge_available = bool(vps["available"])
        total_nodes = 1 if vps["configured"] else 0
        healthy_nodes = 1 if judge_available else 0
        versions = vps.get("compiler_versions") or {}
    else:
        nodes = get_judge_nodes()
        total_nodes = len(nodes)
        healthy_nodes = 0
        for node in nodes:
            try:
                req = urllib.request.Request(f"{node['url']}/health", method="GET")
                with urllib.request.urlopen(req, timeout=4) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("status") == "ok":
                        healthy_nodes += 1
                        judge_available = True
                        if not versions:
                            versions = data.get("compiler_versions") or {}
            except Exception:
                continue

    return {
        "active_mode": active_mode,
        "judge_available": judge_available,
        "total_nodes": total_nodes,
        "healthy_nodes": healthy_nodes,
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
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Execute arbitrary code with custom stdin on the active judge without creating any submission."""
    require_not_temp_locked(user)

    mode = get_active_judge_mode(db)
    if not has_active_judge_configured(db):
        if mode == "vps":
            raise HTTPException(
                503,
                detail={
                    "code": "VPS_JUDGE_NOT_CONFIGURED",
                    "message": "VPS Judging Mode đang bật nhưng máy chủ chấm bài VPS (VPS_JUDGE_URL) chưa được cấu hình.",
                },
            )
        raise HTTPException(
            501,
            detail={
                "code": "JUDGE_NOT_CONFIGURED",
                "message": "Máy chủ chấm bài Docker (JUDGE_SERVER_URL / JUDGE_NODES) chưa được cấu hình.",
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
    result = call_judge_http("/run", payload, method="POST", timeout=60 if mode == "vps" else 30, db=db, mode=mode)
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


@router.websocket("/ws/run")
async def playground_interactive_ws(
    websocket: WebSocket,
    token: str = Query(default=""),
    db: Session = Depends(get_db),
):
    """Relay interactive terminal WebSocket between authenticated user and Docker Judge Worker."""
    user = get_optional_user(token=token, db=db)
    if not user or user.role == "banned" or getattr(user, "is_banned", False) or not getattr(user, "is_approved", True):
        await websocket.close(code=4401)
        return
    if is_user_temp_locked(user):
        await websocket.close(code=4403)
        return

    await websocket.accept()
    if is_vps_judging_mode(db):
        await websocket.send_json({
            "type": "error",
            "message": "Interactive Terminal tạm ngưng khi hệ thống đang chạy ở VPS Judging Mode để đảm bảo tài nguyên chấm bài. Vui lòng dùng nút Chạy code (stdin).",
        })
        await websocket.close()
        return

    candidates = get_judge_ws_candidates()
    if not candidates:
        await websocket.send_json({"type": "error", "message": "Máy chủ chấm bài Docker (JUDGE_SERVER_URL / JUDGE_NODES) chưa được cấu hình."})
        await websocket.close()
        return

    import websockets

    connected_ws = None
    last_err = None
    for ws_url, headers, node_name in candidates:
        try:
            try:
                ctx = websockets.connect(ws_url, additional_headers=headers, open_timeout=8)
            except TypeError:
                ctx = websockets.connect(ws_url, extra_headers=headers, open_timeout=8)
            connected_ws = await ctx.__aenter__()
            break
        except Exception as e:
            last_err = f"{node_name}: {e}"
            continue

    if connected_ws is None:
        try:
            await websocket.send_json({"type": "error", "message": f"Không kết nối được tới Interactive Terminal trên các node Judge: {last_err}"})
        except Exception:
            pass
        try:
            await websocket.close()
        except Exception:
            pass
        return

    try:
        async with connected_ws as judge_ws:
            async def _client_to_judge():
                try:
                    while True:
                        msg = await websocket.receive_text()
                        await judge_ws.send(msg)
                except WebSocketDisconnect:
                    pass

            async def _judge_to_client():
                try:
                    async for msg in judge_ws:
                        await websocket.send_text(msg)
                except Exception:
                    pass

            done, pending = await asyncio.wait(
                [asyncio.create_task(_client_to_judge()), asyncio.create_task(_judge_to_client())],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
    except Exception as e:
        try:
            await websocket.send_json({"type": "error", "message": f"Lỗi Interactive Terminal: {e}"})
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass
