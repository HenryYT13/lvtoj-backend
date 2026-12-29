"""Full Backup & Automated SQLite <-> PocketBase Disaster Recovery Router."""

import io
import json
import os
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import require_admin
from ..backup_service import (
    BackupSecurityError,
    InsufficientDiskSpaceError,
    apply_production_restore,
    compute_next_scheduled_times,
    delete_backup_safely,
    enqueue_backup_job,
    ensure_local_encrypted_artifact,
    get_backup_config,
    inspect_database_topology,
    process_single_backup_job,
    record_backup_audit,
    run_retention_cleanup,
    stage_and_preview_restore,
    update_backup_config,
    verify_backup_record,
)
from ..database import engine, get_db
from ..models import BackupAuditLog, BackupJob, BackupRecord, User
from ..schemas import ApplyBackupRestoreRequest, BackupConfigUpdate, BackupRunRequest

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


def _safe_json(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _serialize_backup_record(r: BackupRecord) -> Dict[str, Any]:
    local_exists = bool(r.local_path and os.path.exists(r.local_path))
    return {
        "id": r.id,
        "backup_uid": r.backup_uid,
        "direction": r.direction,
        "source_engine": r.source_engine,
        "backup_type": r.backup_type,
        "status": r.status,
        "schema_version": r.schema_version,
        "original_size_bytes": r.original_size_bytes,
        "compressed_size_bytes": r.compressed_size_bytes,
        "encrypted_size_bytes": r.encrypted_size_bytes,
        "sha256_plaintext": r.sha256_plaintext,
        "sha256_encrypted": r.sha256_encrypted,
        "encryption_meta": _safe_json(r.encryption_meta_json, {}),
        "local_available": local_exists,
        "remote_available": bool(r.pb_record_id),
        "pb_record_id": r.pb_record_id,
        "pb_backup_key": r.pb_backup_key,
        "secondary_available": bool(r.secondary_location and os.path.exists(r.secondary_location)),
        "verification_status": r.verification_status,
        "verification_detail": r.verification_detail,
        "integrity_ok": bool(r.integrity_ok),
        "fk_check_ok": bool(r.fk_check_ok),
        "includes_external_assets": bool(r.includes_external_assets),
        "retention_tier": r.retention_tier,
        "is_protected": bool(r.is_protected),
        "created_at": (r.created_at.isoformat() + "Z") if r.created_at else None,
        "verified_at": (r.verified_at.isoformat() + "Z") if r.verified_at else None,
        "uploaded_at": (r.uploaded_at.isoformat() + "Z") if r.uploaded_at else None,
    }


def _serialize_backup_job(j: BackupJob) -> Dict[str, Any]:
    return {
        "id": j.id,
        "direction": j.direction,
        "trigger": j.trigger,
        "status": j.status,
        "attempts": j.attempts,
        "max_attempts": j.max_attempts,
        "next_retry_at": (j.next_retry_at.isoformat() + "Z") if j.next_retry_at else None,
        "result_summary": _safe_json(j.result_summary_json, {}),
        "error_message": j.error_message,
        "created_at": (j.created_at.isoformat() + "Z") if j.created_at else None,
        "started_at": (j.started_at.isoformat() + "Z") if j.started_at else None,
        "finished_at": (j.finished_at.isoformat() + "Z") if j.finished_at else None,
    }


def _serialize_audit(a: BackupAuditLog) -> Dict[str, Any]:
    return {
        "id": a.id,
        "action": a.action,
        "actor_username": a.actor_username,
        "backup_uid": a.backup_uid,
        "status": a.status,
        "detail": _safe_json(a.detail_json, {}),
        "created_at": (a.created_at.isoformat() + "Z") if a.created_at else None,
    }


# ---------------------------------------------------------------------------
# Existing Manual Zip Backup / Restore Endpoints (preserved backward compat)
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# Automated Encrypted SQLite <-> PocketBase Backup & Recovery Endpoints
# ---------------------------------------------------------------------------
@router.get("/backups/overview")
def get_backup_overview(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    cfg = get_backup_config(db)
    topology = inspect_database_topology(db)
    next_sched = compute_next_scheduled_times(db)

    records = list(
        db.scalars(
            select(BackupRecord)
            .where(BackupRecord.deleted_at.is_(None))
            .order_by(BackupRecord.created_at.desc(), BackupRecord.id.desc())
            .limit(100)
        ).all()
    )
    jobs = list(
        db.scalars(
            select(BackupJob)
            .order_by(BackupJob.created_at.desc(), BackupJob.id.desc())
            .limit(40)
        ).all()
    )
    audits = list(
        db.scalars(
            select(BackupAuditLog)
            .order_by(BackupAuditLog.created_at.desc(), BackupAuditLog.id.desc())
            .limit(50)
        ).all()
    )

    last_local = next(
        (r for r in records if r.local_path and os.path.exists(r.local_path) and r.verification_status == "verified"),
        None,
    )
    last_remote = next(
        (r for r in records if r.pb_record_id and r.verification_status == "verified"),
        None,
    )
    last_pb_backup = next(
        (r for r in records if r.direction == "pb_to_local" and r.verification_status == "verified"),
        None,
    )

    local_usage_bytes = sum(
        os.path.getsize(r.local_path) for r in records if r.local_path and os.path.exists(r.local_path)
    )
    remote_usage_bytes = sum(int(r.encrypted_size_bytes or 0) for r in records if r.pb_record_id)
    pending_jobs = sum(1 for j in jobs if j.status in ("pending", "running", "retry_wait"))
    failed_jobs = sum(1 for j in jobs if j.status == "failed")
    staged_waiting = sum(1 for r in records if r.status == "staged_local")

    return {
        "settings": cfg,
        "topology": topology,
        "schedule": next_sched,
        "summary": {
            "total_recovery_points": len(records),
            "verified_recovery_points": sum(1 for r in records if r.verification_status == "verified"),
            "failed_verification": sum(1 for r in records if r.verification_status == "failed"),
            "staged_waiting_upload": staged_waiting,
            "pending_jobs": pending_jobs,
            "failed_jobs": failed_jobs,
            "local_storage_bytes": local_usage_bytes,
            "max_local_storage_bytes": int(cfg["max_local_storage_mb"]) * 1024 * 1024,
            "remote_storage_bytes": remote_usage_bytes,
            "max_remote_storage_bytes": int(cfg["max_remote_storage_mb"]) * 1024 * 1024,
            "last_local_backup": _serialize_backup_record(last_local) if last_local else None,
            "last_remote_backup": _serialize_backup_record(last_remote) if last_remote else None,
            "last_pb_backup": _serialize_backup_record(last_pb_backup) if last_pb_backup else None,
        },
        "recovery_points": [_serialize_backup_record(r) for r in records],
        "jobs": [_serialize_backup_job(j) for j in jobs],
        "audit_logs": [_serialize_audit(a) for a in audits],
    }


@router.get("/backups/settings")
def get_backup_settings_endpoint(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    return get_backup_config(db)


@router.put("/backups/settings")
def update_backup_settings_endpoint(
    body: BackupConfigUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    try:
        return update_backup_config(db, body.model_dump(exclude_unset=True), actor=admin)
    except BackupSecurityError as e:
        raise HTTPException(400, str(e))


@router.post("/backups/run")
def trigger_manual_backup(
    body: Optional[BackupRunRequest] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    req = body or BackupRunRequest()
    directions = ["sqlite_to_pb", "pb_to_local"] if req.direction == "both" else [req.direction]
    results = []
    for d in directions:
        job = enqueue_backup_job(
            db,
            direction=d,
            trigger="manual",
            requested_by=admin.id,
            force=req.force,
        )
        if not job:
            continue
        if req.synchronous:
            res = process_single_backup_job(db, job.id, force=req.force)
            db.refresh(job)
            results.append({"direction": d, "job": _serialize_backup_job(job), "result": res})
        else:
            results.append({"direction": d, "job": _serialize_backup_job(job)})
    return {"status": "completed" if req.synchronous else "queued", "runs": results}


@router.post("/backups/{backup_uid}/verify")
def verify_backup_endpoint(
    backup_uid: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    try:
        return verify_backup_record(db, backup_uid, actor=admin)
    except BackupSecurityError as e:
        raise HTTPException(400, str(e))
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.get("/backups/{backup_uid}/download")
def download_encrypted_backup_endpoint(
    backup_uid: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Stream an encrypted `.lvtbak` artifact directly to an authenticated admin (never public)."""
    try:
        rec = db.scalar(
            select(BackupRecord).where(
                BackupRecord.backup_uid == backup_uid,
                BackupRecord.deleted_at.is_(None),
            )
        )
        if not rec:
            raise HTTPException(404, "Backup not found")

        tmp_dir: Optional[str] = None
        if rec.local_path and os.path.exists(rec.local_path):
            file_path = rec.local_path
        else:
            tmp_dir = tempfile.mkdtemp(prefix="lvtoj-dl-")
            file_path = ensure_local_encrypted_artifact(rec, dest_dir=tmp_dir)

        record_backup_audit(db, action="backup_downloaded", actor=admin, backup_uid=rec.backup_uid)

        def _stream():
            try:
                with open(file_path, "rb") as fh:
                    while True:
                        chunk = fh.read(262144)
                        if not chunk:
                            break
                        yield chunk
            finally:
                if tmp_dir and os.path.exists(tmp_dir):
                    import shutil as _shutil
                    _shutil.rmtree(tmp_dir, ignore_errors=True)

        return StreamingResponse(
            _stream(),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{rec.backup_uid}.lvtbak"',
                "Cache-Control": "no-store, private",
            },
        )
    except HTTPException:
        raise
    except (BackupSecurityError, FileNotFoundError) as e:
        raise HTTPException(404, str(e))


@router.post("/backups/{backup_uid}/stage-restore")
def stage_restore_endpoint(
    backup_uid: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    try:
        return stage_and_preview_restore(db, backup_uid, actor=admin)
    except BackupSecurityError as e:
        raise HTTPException(400, str(e))
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(400, f"Staging restoration failed: {e}")


@router.post("/backups/{backup_uid}/apply-restore")
def apply_restore_endpoint(
    backup_uid: str,
    body: ApplyBackupRestoreRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    try:
        return apply_production_restore(
            db,
            backup_uid,
            approve_production_restore=body.approve_production_restore,
            confirmation_code=body.confirmation_code,
            actor=admin,
        )
    except PermissionError as e:
        raise HTTPException(409, str(e))
    except BackupSecurityError as e:
        raise HTTPException(400, str(e))
    except ValueError as e:
        raise HTTPException(404, str(e))
    except InsufficientDiskSpaceError as e:
        raise HTTPException(507, str(e))
    except Exception as e:
        raise HTTPException(500, str(e))


@router.post("/backups/retention/cleanup")
def retention_cleanup_endpoint(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    return run_retention_cleanup(db, actor=admin)


@router.delete("/backups/{backup_uid}")
def delete_backup_endpoint(
    backup_uid: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    try:
        return delete_backup_safely(db, backup_uid, actor=admin)
    except PermissionError as e:
        raise HTTPException(409, str(e))
    except BackupSecurityError as e:
        raise HTTPException(400, str(e))
    except ValueError as e:
        raise HTTPException(404, str(e))
