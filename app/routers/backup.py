"""Full Backup & Restore for LVTOJ SQLite DB and PocketBase DB."""

import io
import json
import os
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from typing import List

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile

from ..auth import require_admin
from ..database import engine
from ..models import User

router = APIRouter(prefix="/api/admin", tags=["backup"])

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SQLITE_DB_PATH = os.path.join(_BACKEND_DIR, "data", "oj.db")
_PB_DB_CANDIDATES = [
    os.getenv("POCKETBASE_DATA_DB", "").strip(),
    "/home/ttd/pocketbase/pb_data/data.db",
]


def _find_pb_db() -> str:
    for path in _PB_DB_CANDIDATES:
        if path and os.path.exists(path):
            return path
    return ""


def _sqlite_snapshot_bytes(src_path: str) -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        src = sqlite3.connect(src_path)
        dst = sqlite3.connect(tmp_path)
        src.backup(dst)
        dst.close()
        src.close()
        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _sqlite_restore_from_bytes(raw_bytes: bytes, dest_path: str) -> None:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        tmp.write(raw_bytes)
        tmp_path = tmp.name
    try:
        chk = sqlite3.connect(tmp_path)
        res = chk.execute("PRAGMA integrity_check").fetchone()
        if not res or res[0] != "ok":
            chk.close()
            raise ValueError("File SQLite backup không hợp lệ (integrity_check failed)")
        dst = sqlite3.connect(dest_path)
        chk.backup(dst)
        dst.close()
        chk.close()
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


@router.get("/backup")
def download_full_backup(_: User = Depends(require_admin)):
    """Download a .zip containing consistent snapshots of SQLite oj.db and PocketBase data.db."""
    if not os.path.exists(_SQLITE_DB_PATH):
        raise HTTPException(404, "Không tìm thấy file SQLite oj.db")

    buf = io.BytesIO()
    included: List[str] = []
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("oj.db", _sqlite_snapshot_bytes(_SQLITE_DB_PATH))
        included.append("oj.db")

        pb_path = _find_pb_db()
        if pb_path:
            zf.writestr("pb_data.db", _sqlite_snapshot_bytes(pb_path))
            included.append("pb_data.db")

        zf.writestr(
            "metadata.json",
            json.dumps(
                {
                    "created_at": datetime.utcnow().isoformat() + "Z",
                    "included": included,
                },
                indent=2,
            ),
        )

    buf.seek(0)
    stamp = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="lvtoj-backup-{stamp}.zip"'},
    )


@router.post("/restore")
async def restore_full_backup(
    file: UploadFile = File(...),
    _: User = Depends(require_admin),
):
    """Restore SQLite oj.db (and PocketBase data.db if included) from a backup .zip."""
    if not (file.filename or "").lower().endswith(".zip"):
        raise HTTPException(400, "Vui lòng chọn tệp backup định dạng .zip")

    raw = await file.read()
    restored: List[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = set(zf.namelist())
            if "oj.db" not in names:
                raise HTTPException(400, "File .zip không chứa oj.db")

            engine.dispose()
            _sqlite_restore_from_bytes(zf.read("oj.db"), _SQLITE_DB_PATH)
            restored.append("oj.db")

            pb_path = _find_pb_db()
            if "pb_data.db" in names and pb_path:
                _sqlite_restore_from_bytes(zf.read("pb_data.db"), pb_path)
                restored.append("pb_data.db")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"Lỗi khi khôi phục backup: {e}")

    return {"status": "ok", "restored": restored}
