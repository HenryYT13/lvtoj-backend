"""Automated SQLite <-> PocketBase Backup & Disaster Recovery Service.

Implements:
- Consistent SQLite Online Backup API snapshots (WAL-safe, non-blocking, busy_timeout)
- Snapshot verification (PRAGMA integrity_check, PRAGMA foreign_key_check, SHA-256, schema version)
- Streaming chunked AES-256-GCM authenticated encryption at rest (constant low RAM)
- Safe tar.gz recovery bundling (SQLite DB + manifest + optional external assets, anti-traversal)
- Direction A: LVT Judge SQLite -> Private PocketBase collection `lvt_database_backups`
  (with local staging & automatic retry upload when PocketBase is offline)
- Direction B: PocketBase -> Encrypted local archive via PocketBase `/api/backups`
- Optional 3rd failure-domain mirror (`secondary_backup_dir`)
- Configurable GFS retention (hourly / daily / weekly) + disk quota enforcement
  (NEVER deletes last known-good backup or production DB)
- Safe staged restoration, preview, pre-restore safety snapshot, maintenance mode,
  atomic replacement, health verification, and automatic rollback on failure
- Persistent job queue, crash recovery, deduplication, and immutable audit logs
"""

from datetime import datetime, timedelta
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import struct
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.parse
import zipfile

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import config
from .database import SessionLocal, engine
from .models import BackupAuditLog, BackupJob, BackupRecord, SystemSetting, User
from .pb_client import PocketBaseClient

# ---------------------------------------------------------------------------
# Constants & Runtime Locks
# ---------------------------------------------------------------------------
BACKUP_CONFIG_KEY = "backup_config_json"
BACKUP_LAST_SQLITE_AT_KEY = "backup_last_sqlite_at"
BACKUP_LAST_PB_AT_KEY = "backup_last_pb_at"
BACKUP_LAST_SQLITE_FP_KEY = "backup_last_sqlite_fp"
BACKUP_LAST_PB_KEY_KEY = "backup_last_pb_key"

ENCRYPTION_MAGIC = b"LVTBK01\x00"
ENCRYPTION_CHUNK_SIZE = 256 * 1024  # 256 KB streaming chunks

REQUIRED_LVTOJ_TABLES = frozenset({
    "users",
    "problems",
    "test_cases",
    "submissions",
    "contests",
    "system_settings",
})

EXCLUDED_ASSET_PATTERNS = (
    ".env",
    ".git",
    "backups",
    ".lvtbak",
    ".key",
    ".pem",
    "-wal",
    "-shm",
    "-journal",
)

DEFAULT_BACKUP_CONFIG: Dict[str, Any] = {
    "auto_backup_enabled": False,
    "sqlite_to_pb_enabled": True,
    "pb_to_local_enabled": True,
    "sqlite_interval_minutes": 15,
    "pb_interval_hours": 24,
    "retain_hourly_hours": 24,
    "retain_daily_days": 7,
    "retain_weekly_weeks": 4,
    "max_local_storage_mb": 1500,
    "max_remote_storage_mb": 2000,
    "min_free_disk_mb": 1024,
    "secondary_backup_dir": "",
}

_source_locks: Dict[str, threading.Lock] = {
    "sqlite": threading.Lock(),
    "pocketbase": threading.Lock(),
}
_maintenance_lock = threading.Lock()
_maintenance_mode = False


class InsufficientDiskSpaceError(RuntimeError):
    """Raised when free disk space is below the safety reserve."""


class BackupSecurityError(ValueError):
    """Raised on invalid backup paths, path traversal, or tampered ciphertext."""


# ---------------------------------------------------------------------------
# Maintenance Mode Guard (in-process atomic flag during production swap)
# ---------------------------------------------------------------------------
def is_maintenance_mode() -> bool:
    with _maintenance_lock:
        return _maintenance_mode


def set_maintenance_mode(enabled: bool) -> None:
    global _maintenance_mode
    with _maintenance_lock:
        _maintenance_mode = bool(enabled)


# ---------------------------------------------------------------------------
# Paths, DB Engine Detection, & Encryption Key Management
# ---------------------------------------------------------------------------
def get_sqlite_db_path() -> str:
    url = config.DATABASE_URL or ""
    if url.startswith("sqlite:///"):
        return os.path.abspath(url[len("sqlite:///"):])
    if config.TEST_MODE:
        raise RuntimeError("Refusing production SQLite fallback in pytest")
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "oj.db"))


def get_backup_root_dir() -> str:
    root = os.path.abspath(config.BACKUP_LOCAL_DIR)
    os.makedirs(root, exist_ok=True)
    return root


def get_instance_name() -> str:
    return config.BACKUP_INSTANCE_NAME or socket.gethostname()


def get_encryption_key_info() -> Tuple[bytes, Dict[str, Any]]:
    """Return master key material + non-secret metadata.

    Prefers dedicated `BACKUP_ENCRYPTION_KEY`. Falls back deterministically to
    HKDF-derived key from `SECRET_KEY` (clearly reported in admin UI so operators
    know how to recover backups after a server failure). Never logs or exports raw keys.
    """
    dedicated = config.BACKUP_ENCRYPTION_KEY
    if dedicated:
        key_material = dedicated.encode("utf-8")
        key_id = hashlib.sha256(b"lvtoj-key-id:" + key_material).hexdigest()[:12]
        return key_material, {
            "cipher": "AES-256-GCM-CHUNKED",
            "format": "LVTBK01",
            "kdf": "HKDF-SHA256",
            "chunk_size": ENCRYPTION_CHUNK_SIZE,
            "key_source": "dedicated_backup_key",
            "key_fingerprint": key_id,
        }
    fallback = config.SECRET_KEY.encode("utf-8")
    key_id = hashlib.sha256(b"lvtoj-secret-key-id:" + fallback).hexdigest()[:12]
    return fallback, {
        "cipher": "AES-256-GCM-CHUNKED",
        "format": "LVTBK01",
        "kdf": "HKDF-SHA256",
        "chunk_size": ENCRYPTION_CHUNK_SIZE,
        "key_source": "derived_from_secret_key",
        "key_fingerprint": key_id,
    }


def _derive_aead_key(master_material: bytes, salt: bytes) -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"lvtoj-backup-aead-v1",
    )
    return hkdf.derive(master_material)


def _chunk_nonce(base_nonce: bytes, chunk_idx: int) -> bytes:
    # 12-byte GCM nonce: first 4 bytes fixed + last 8 bytes XORed with chunk index
    prefix = base_nonce[:4]
    tail = int.from_bytes(base_nonce[4:], "big") ^ chunk_idx
    return prefix + tail.to_bytes(8, "big")


def encrypt_file_stream(src_path: str, dst_path: str, *, key_material: Optional[bytes] = None) -> Dict[str, Any]:
    """Stream-encrypt `src_path` -> `dst_path` using chunked AES-256-GCM.

    Returns plaintext/ciphertext sizes, SHA-256 checksums, and non-secret encryption metadata.
    Constant ~1 MB RAM usage regardless of file size.
    """
    if key_material is None:
        key_material, meta = get_encryption_key_info()
    else:
        meta = {
            "cipher": "AES-256-GCM-CHUNKED",
            "format": "LVTBK01",
            "kdf": "HKDF-SHA256",
            "chunk_size": ENCRYPTION_CHUNK_SIZE,
            "key_source": "explicit_key",
            "key_fingerprint": hashlib.sha256(b"lvtoj-key-id:" + key_material).hexdigest()[:12],
        }

    salt = secrets.token_bytes(16)
    base_nonce = secrets.token_bytes(12)
    aead = AESGCM(_derive_aead_key(key_material, salt))

    h_plain = hashlib.sha256()
    h_enc = hashlib.sha256()
    plain_size = 0
    enc_size = 0

    header = ENCRYPTION_MAGIC + salt + base_nonce + struct.pack(">I", ENCRYPTION_CHUNK_SIZE)
    with open(src_path, "rb") as fin, open(dst_path, "wb") as fout:
        fout.write(header)
        h_enc.update(header)
        enc_size += len(header)

        chunk_idx = 0
        while True:
            chunk = fin.read(ENCRYPTION_CHUNK_SIZE)
            if not chunk:
                break
            h_plain.update(chunk)
            plain_size += len(chunk)
            aad = ENCRYPTION_MAGIC + struct.pack(">Q", chunk_idx)
            ct = aead.encrypt(_chunk_nonce(base_nonce, chunk_idx), chunk, aad)
            frame = struct.pack(">I", len(ct)) + ct
            fout.write(frame)
            h_enc.update(frame)
            enc_size += len(frame)
            chunk_idx += 1

        # Authenticated final terminator frame (empty plaintext with end-of-stream flag in AAD)
        eof_aad = ENCRYPTION_MAGIC + b"EOF" + struct.pack(">Q", chunk_idx)
        eof_ct = aead.encrypt(_chunk_nonce(base_nonce, chunk_idx), b"", eof_aad)
        eof_frame = struct.pack(">I", 0) + struct.pack(">I", len(eof_ct)) + eof_ct
        fout.write(eof_frame)
        h_enc.update(eof_frame)
        enc_size += len(eof_frame)

    return {
        "plaintext_size": plain_size,
        "encrypted_size": enc_size,
        "sha256_plaintext": h_plain.hexdigest(),
        "sha256_encrypted": h_enc.hexdigest(),
        "encryption_meta": meta,
    }


def decrypt_file_stream(src_path: str, dst_path: str, *, key_material: Optional[bytes] = None) -> Dict[str, Any]:
    """Stream-decrypt `src_path` -> `dst_path`, authenticating every chunk and EOF marker.

    Raises BackupSecurityError on tampered, truncated, malformed, or wrong-key artifacts.
    """
    if key_material is None:
        key_material, _ = get_encryption_key_info()

    h_plain = hashlib.sha256()
    h_enc = hashlib.sha256()
    plain_size = 0
    enc_size = 0

    try:
        with open(src_path, "rb") as fin, open(dst_path, "wb") as fout:
            header = fin.read(8 + 16 + 12 + 4)
            if len(header) != 40 or header[:8] != ENCRYPTION_MAGIC:
                raise BackupSecurityError("Invalid encrypted backup header")
            h_enc.update(header)
            enc_size += len(header)

            salt = header[8:24]
            base_nonce = header[24:36]
            chunk_size = struct.unpack(">I", header[36:40])[0]
            if chunk_size <= 0 or chunk_size > 16 * 1024 * 1024:
                raise BackupSecurityError("Invalid encrypted backup chunk size")

            aead = AESGCM(_derive_aead_key(key_material, salt))
            chunk_idx = 0
            eof_seen = False

            while True:
                len_bytes = fin.read(4)
                if len(len_bytes) != 4:
                    raise BackupSecurityError("Truncated encrypted backup stream")
                h_enc.update(len_bytes)
                enc_size += 4
                frame_len = struct.unpack(">I", len_bytes)[0]

                if frame_len == 0:
                    eof_len_bytes = fin.read(4)
                    if len(eof_len_bytes) != 4:
                        raise BackupSecurityError("Truncated encrypted EOF marker")
                    h_enc.update(eof_len_bytes)
                    enc_size += 4
                    eof_len = struct.unpack(">I", eof_len_bytes)[0]
                    eof_ct = fin.read(eof_len)
                    if len(eof_ct) != eof_len:
                        raise BackupSecurityError("Truncated encrypted EOF tag")
                    h_enc.update(eof_ct)
                    enc_size += len(eof_ct)
                    eof_aad = ENCRYPTION_MAGIC + b"EOF" + struct.pack(">Q", chunk_idx)
                    aead.decrypt(_chunk_nonce(base_nonce, chunk_idx), eof_ct, eof_aad)
                    trailing = fin.read(1)
                    if trailing:
                        raise BackupSecurityError("Unexpected trailing data after encrypted EOF")
                    eof_seen = True
                    break

                if frame_len > chunk_size + 1024:
                    raise BackupSecurityError("Encrypted chunk exceeds expected frame size")
                ct = fin.read(frame_len)
                if len(ct) != frame_len:
                    raise BackupSecurityError("Truncated encrypted chunk payload")
                h_enc.update(ct)
                enc_size += len(ct)

                aad = ENCRYPTION_MAGIC + struct.pack(">Q", chunk_idx)
                pt = aead.decrypt(_chunk_nonce(base_nonce, chunk_idx), ct, aad)
                fout.write(pt)
                h_plain.update(pt)
                plain_size += len(pt)
                chunk_idx += 1

            if not eof_seen:
                raise BackupSecurityError("Missing authenticated EOF marker")
    except BackupSecurityError:
        if os.path.exists(dst_path):
            os.remove(dst_path)
        raise
    except Exception as e:
        if os.path.exists(dst_path):
            os.remove(dst_path)
        raise BackupSecurityError(f"Decryption/authentication failed: {e}")

    return {
        "plaintext_size": plain_size,
        "encrypted_size": enc_size,
        "sha256_plaintext": h_plain.hexdigest(),
        "sha256_encrypted": h_enc.hexdigest(),
    }


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(262144)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Persistent Settings & Audit Helpers
# ---------------------------------------------------------------------------
def get_backup_config(db: Session) -> Dict[str, Any]:
    cfg = dict(DEFAULT_BACKUP_CONFIG)
    if config.BACKUP_SECONDARY_DIR:
        cfg["secondary_backup_dir"] = config.BACKUP_SECONDARY_DIR
    try:
        rec = db.get(SystemSetting, BACKUP_CONFIG_KEY)
        if rec and rec.value:
            loaded = json.loads(rec.value)
            if isinstance(loaded, dict):
                for k in DEFAULT_BACKUP_CONFIG:
                    if k in loaded and loaded[k] is not None:
                        cfg[k] = loaded[k]
    except Exception:
        pass
    # Clamp numeric bounds safely
    cfg["sqlite_interval_minutes"] = max(1, min(1440, int(cfg["sqlite_interval_minutes"])))
    cfg["pb_interval_hours"] = max(1, min(168, int(cfg["pb_interval_hours"])))
    cfg["retain_hourly_hours"] = max(1, min(168, int(cfg["retain_hourly_hours"])))
    cfg["retain_daily_days"] = max(1, min(90, int(cfg["retain_daily_days"])))
    cfg["retain_weekly_weeks"] = max(1, min(52, int(cfg["retain_weekly_weeks"])))
    cfg["max_local_storage_mb"] = max(50, min(50000, int(cfg["max_local_storage_mb"])))
    cfg["max_remote_storage_mb"] = max(50, min(100000, int(cfg["max_remote_storage_mb"])))
    cfg["min_free_disk_mb"] = max(64, min(20000, int(cfg["min_free_disk_mb"])))
    return cfg


def update_backup_config(db: Session, updates: Dict[str, Any], *, actor: Optional[User] = None) -> Dict[str, Any]:
    cfg = get_backup_config(db)
    for k, v in updates.items():
        if k in DEFAULT_BACKUP_CONFIG and v is not None:
            if k == "secondary_backup_dir":
                v = str(v).strip()
                if v and ".." in v.split(os.sep):
                    raise BackupSecurityError("Invalid secondary_backup_dir path")
            cfg[k] = v
    now = datetime.utcnow()
    rec = db.get(SystemSetting, BACKUP_CONFIG_KEY)
    raw = json.dumps(cfg, sort_keys=True)
    if rec is None:
        db.add(SystemSetting(key=BACKUP_CONFIG_KEY, value=raw, updated_at=now, updated_by=actor.id if actor else None))
    else:
        rec.value = raw
        rec.updated_at = now
        rec.updated_by = actor.id if actor else None
    record_backup_audit(
        db,
        action="settings_updated",
        actor=actor,
        detail={"updated_keys": sorted(updates.keys())},
        commit=False,
    )
    db.commit()
    return get_backup_config(db)


def _set_sys_val(db: Session, key: str, value: str) -> None:
    now = datetime.utcnow()
    rec = db.get(SystemSetting, key)
    if rec is None:
        db.add(SystemSetting(key=key, value=value, updated_at=now))
    else:
        rec.value = value
        rec.updated_at = now


def _get_sys_val(db: Session, key: str) -> Optional[str]:
    rec = db.get(SystemSetting, key)
    return rec.value if rec and rec.value else None


def record_backup_audit(
    db: Session,
    *,
    action: str,
    actor: Optional[User] = None,
    backup_uid: Optional[str] = None,
    status: str = "ok",
    detail: Optional[Dict[str, Any]] = None,
    commit: bool = True,
) -> BackupAuditLog:
    row = BackupAuditLog(
        action=action,
        actor_id=actor.id if actor else None,
        actor_username=actor.username if actor else "system",
        backup_uid=backup_uid,
        status=status,
        detail_json=json.dumps(detail or {}, ensure_ascii=False),
        created_at=datetime.utcnow(),
    )
    db.add(row)
    if commit:
        db.commit()
    return row


# ---------------------------------------------------------------------------
# Disk Space, Topology, & External Asset Inspection
# ---------------------------------------------------------------------------
def check_disk_space_available(target_dir: str, required_bytes: int, min_free_mb: int) -> Dict[str, Any]:
    os.makedirs(target_dir, exist_ok=True)
    usage = shutil.disk_usage(target_dir)
    min_free_bytes = int(min_free_mb) * 1024 * 1024
    ok = usage.free >= (required_bytes + min_free_bytes)
    return {
        "ok": ok,
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "required_bytes": required_bytes,
        "min_free_bytes": min_free_bytes,
    }


def discover_external_asset_dirs() -> List[Tuple[str, str]]:
    """Return list of `(archive_prefix, absolute_dir)` for existing external persistent asset directories."""
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    candidates: List[Tuple[str, str]] = []
    seen = set()

    for idx, p in enumerate(config.BACKUP_ASSET_DIRS):
        ap = os.path.abspath(p)
        if os.path.isdir(ap) and ap not in seen:
            seen.add(ap)
            candidates.append((f"configured_{idx}_{os.path.basename(ap) or 'assets'}", ap))

    # Test backups must not discover real repository assets by default.
    for rel in (() if config.TEST_MODE else ("data/uploads", "uploads", "static")):
        ap = os.path.abspath(os.path.join(backend_dir, rel))
        if os.path.isdir(ap) and ap not in seen:
            seen.add(ap)
            candidates.append((rel.replace("/", "_"), ap))

    return candidates


def _is_excluded_asset_path(rel_path: str) -> bool:
    parts = rel_path.replace("\\", "/").split("/")
    for part in parts:
        low = part.lower()
        if low in (".env", ".git", "backups", "__pycache__"):
            return True
        if any(low.endswith(ext) for ext in (".lvtbak", ".key", ".pem", "-wal", "-shm", "-journal")):
            return True
    return False


def inspect_database_topology(db: Session, pb_client: Optional[PocketBaseClient] = None) -> Dict[str, Any]:
    """Inspect local SQLite engine, WAL/SHM files, external assets, disk, and PocketBase failure domain."""
    db_path = get_sqlite_db_path()
    wal_path = f"{db_path}-wal"
    shm_path = f"{db_path}-shm"

    journal_mode = "unknown"
    sqlite_ver = sqlite3.sqlite_version
    table_count = 0
    if os.path.exists(db_path):
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            jm = conn.execute("PRAGMA journal_mode").fetchone()
            journal_mode = str(jm[0]).lower() if jm else "unknown"
            tc = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()
            table_count = int(tc[0]) if tc else 0
        finally:
            conn.close()

    pb = pb_client or _make_pb_backup_client()
    pb_health = pb.health_check(timeout=5)
    pb_host = urllib.parse.urlsplit(pb.base_url).hostname if pb.base_url else ""
    local_hosts = {"localhost", "127.0.0.1", "::1", socket.gethostname()}
    shares_host = bool(pb_host and pb_host in local_hosts)

    cfg = get_backup_config(db)
    backup_root = get_backup_root_dir()
    disk = shutil.disk_usage(backup_root)
    asset_dirs = discover_external_asset_dirs()
    _, key_meta = get_encryption_key_info()

    return {
        "database_engine": "sqlite",
        "sqlite_version": sqlite_ver,
        "database_path": db_path,
        "database_size_bytes": os.path.getsize(db_path) if os.path.exists(db_path) else 0,
        "wal_exists": os.path.exists(wal_path),
        "wal_size_bytes": os.path.getsize(wal_path) if os.path.exists(wal_path) else 0,
        "shm_exists": os.path.exists(shm_path),
        "shm_size_bytes": os.path.getsize(shm_path) if os.path.exists(shm_path) else 0,
        "journal_mode": journal_mode,
        "table_count": table_count,
        "external_asset_dirs": [p for _, p in asset_dirs],
        "backup_local_dir": backup_root,
        "disk_total_bytes": disk.total,
        "disk_free_bytes": disk.free,
        "pocketbase_configured": pb.enabled,
        "pocketbase_url": pb.base_url,
        "pocketbase_reachable": bool(pb_health.get("reachable")),
        "pocketbase_health_detail": pb_health.get("message") or pb_health.get("detail") or "",
        "pocketbase_collection": config.POCKETBASE_BACKUP_COLLECTION,
        "failure_domain": {
            "source_host": get_instance_name(),
            "pocketbase_host": pb_host or None,
            "independent_from_pocketbase": bool(pb_host) and not shares_host,
            "secondary_destination_configured": bool(cfg.get("secondary_backup_dir")),
            "warning": (
                "PocketBase appears to run on the same host; protects against logical corruption/accidental deletion, not full host failure."
                if shares_host
                else "LVT Judge and PocketBase use distinct endpoints; verify separate physical hosts/volumes for full host-failure resilience."
            ),
        },
        "encryption": key_meta,
    }


def _make_pb_backup_client() -> PocketBaseClient:
    return PocketBaseClient(
        base_url=config.POCKETBASE_URL,
        email=config.POCKETBASE_BACKUP_EMAIL,
        password=config.POCKETBASE_BACKUP_PASSWORD,
    )


# ---------------------------------------------------------------------------
# SQLite-Safe Consistent Snapshot, Verification, & Change Detection
# ---------------------------------------------------------------------------
def compute_sqlite_change_fingerprint(db_path: Optional[str] = None) -> str:
    """Compute a fast, deterministic fingerprint of application data & external assets
    (excluding internal `backup_*` metadata tables/settings so recording a backup never
    triggers spurious redundant backups on the next schedule tick).
    """
    path = db_path or get_sqlite_db_path()
    parts: Dict[str, Any] = {}

    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        tables = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
            if not r[0].startswith("sqlite_") and r[0] not in ("backup_records", "backup_jobs", "backup_audit_logs")
        ]
        summary: Dict[str, Any] = {}
        for t in tables:
            try:
                cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{t}")').fetchall()}
                if t == "system_settings":
                    row = conn.execute(
                        "SELECT COUNT(*), MAX(updated_at), SUM(LENGTH(COALESCE(value, ''))) "
                        "FROM system_settings WHERE key NOT LIKE 'backup_%'"
                    ).fetchone()
                    summary[t] = list(row) if row else []
                elif t == "problems":
                    row = conn.execute(
                        "SELECT COUNT(*), MAX(id), SUM(LENGTH(COALESCE(title,'')) + "
                        "LENGTH(COALESCE(statement_md,'')) + LENGTH(COALESCE(statement_md_en,''))) FROM problems"
                    ).fetchone()
                    summary[t] = list(row) if row else []
                elif "id" in cols and "updated_at" in cols:
                    row = conn.execute(f'SELECT COUNT(*), MAX(id), MAX(updated_at) FROM "{t}"').fetchone()
                    summary[t] = list(row) if row else []
                elif "id" in cols:
                    row = conn.execute(f'SELECT COUNT(*), MAX(id) FROM "{t}"').fetchone()
                    summary[t] = list(row) if row else []
                else:
                    cnt = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                    summary[t] = [cnt]
            except Exception:
                pass
        sv = conn.execute("PRAGMA schema_version").fetchone()
        parts["schema_version_int"] = sv[0] if sv else 0
        parts["tables"] = summary
    finally:
        conn.close()

    # Include external asset file list (mtime + size)
    asset_sig = []
    for prefix, ap in discover_external_asset_dirs():
        for root, dirs, files in os.walk(ap):
            dirs[:] = sorted(d for d in dirs if not _is_excluded_asset_path(d))
            for fname in sorted(files):
                fp = os.path.join(root, fname)
                rel = os.path.relpath(fp, ap)
                if _is_excluded_asset_path(rel):
                    continue
                fst = os.stat(fp)
                asset_sig.append((prefix, rel, fst.st_size, fst.st_mtime_ns))
    parts["assets"] = asset_sig

    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode("utf-8")).hexdigest()


def inspect_sqlite_snapshot(snapshot_path: str) -> Dict[str, Any]:
    """Run PRAGMA integrity_check, PRAGMA foreign_key_check, schema version hash, and row counts."""
    conn = sqlite3.connect(snapshot_path, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        ic_rows = conn.execute("PRAGMA integrity_check").fetchall()
        integrity_ok = bool(ic_rows) and len(ic_rows) == 1 and str(ic_rows[0][0]).lower() == "ok"
        integrity_detail = "; ".join(str(r[0]) for r in ic_rows[:5])

        fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        fk_ok = len(fk_rows) == 0

        ddl_rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type, name"
        ).fetchall()
        schema_hash = hashlib.sha256(
            json.dumps(ddl_rows, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:16]
        tables = sorted(r[1] for r in ddl_rows if r[0] == "table" and not r[1].startswith("sqlite_"))

        counts: Dict[str, int] = {}
        for t in ("users", "problems", "test_cases", "contests", "exams", "submissions", "system_settings",
                  "test_validation_jobs", "test_repair_revisions", "statement_validation_jobs", "statement_repair_revisions"):
            if t in tables:
                counts[t] = int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])

        missing_required = sorted(REQUIRED_LVTOJ_TABLES - set(tables))
        return {
            "integrity_ok": integrity_ok,
            "integrity_detail": integrity_detail,
            "fk_check_ok": fk_ok,
            "fk_violations_count": len(fk_rows),
            "schema_version": f"sqlite-{sqlite3.sqlite_version}-{schema_hash}",
            "tables": tables,
            "missing_required_tables": missing_required,
            "row_counts": counts,
            "size_bytes": os.path.getsize(snapshot_path),
        }
    finally:
        conn.close()


def create_consistent_sqlite_snapshot(src_path: str, dst_path: str) -> Dict[str, Any]:
    """Create a consistent SQLite snapshot using the SQLite Online Backup API (WAL-safe)."""
    if not os.path.exists(src_path):
        raise FileNotFoundError(f"SQLite database not found: {src_path}")

    last_err: Optional[Exception] = None
    for attempt in range(3):
        src = None
        dst = None
        try:
            src = sqlite3.connect(src_path, timeout=30)
            src.execute("PRAGMA busy_timeout=30000")
            dst = sqlite3.connect(dst_path, timeout=30)
            dst.execute("PRAGMA busy_timeout=30000")
            # Copy in 250-page increments (~1 MB) yielding 10 ms between batches so live writers aren't starved
            src.backup(dst, pages=250, sleep=0.01)
            dst.commit()
            dst.close()
            dst = None
            src.close()
            src = None
            info = inspect_sqlite_snapshot(dst_path)
            if not info["integrity_ok"]:
                raise RuntimeError(f"SQLite snapshot failed PRAGMA integrity_check: {info['integrity_detail']}")
            return info
        except sqlite3.OperationalError as e:
            last_err = e
            if dst:
                dst.close()
            if src:
                src.close()
            if os.path.exists(dst_path):
                os.remove(dst_path)
            time.sleep(0.25 * (attempt + 1))
        finally:
            if dst:
                try:
                    dst.close()
                except Exception:
                    pass
            if src:
                try:
                    src.close()
                except Exception:
                    pass
    raise RuntimeError(f"SQLite online backup failed after retries: {last_err}")


def safe_extract_tar_gz(archive_path: str, dest_dir: str) -> List[str]:
    """Safely extract a `.tar.gz` recovery bundle while blocking path traversal, symlinks, and special files."""
    dest_abs = os.path.abspath(dest_dir)
    os.makedirs(dest_abs, exist_ok=True)
    extracted: List[str] = []

    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            name = member.name
            if not name or name.startswith("/") or name.startswith("\\") or ".." in name.replace("\\", "/").split("/"):
                raise BackupSecurityError(f"Blocked unsafe archive path: {name!r}")
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise BackupSecurityError(f"Blocked unsafe archive member type: {name!r}")
            target_path = os.path.abspath(os.path.join(dest_abs, name))
            if not (target_path == dest_abs or target_path.startswith(dest_abs + os.sep)):
                raise BackupSecurityError(f"Archive member escapes staging directory: {name!r}")
            if member.isdir():
                os.makedirs(target_path, exist_ok=True)
            elif member.isfile():
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                src_f = tf.extractfile(member)
                if src_f is None:
                    continue
                with src_f, open(target_path, "wb") as out_f:
                    shutil.copyfileobj(src_f, out_f, length=262144)
                extracted.append(name)
    return extracted


def _validate_backup_uid(uid: str) -> str:
    if not uid or not re.match(r"^[A-Za-z0-9._-]{4,80}$", uid):
        raise BackupSecurityError("Invalid backup identifier")
    return uid


# ---------------------------------------------------------------------------
# Direction A: LVT Judge SQLite -> PocketBase (with local staging & 3rd mirror)
# ---------------------------------------------------------------------------
def run_sqlite_to_pb_backup(
    db: Session,
    *,
    trigger: str = "scheduled",
    force: bool = False,
    actor: Optional[User] = None,
    pb_client: Optional[PocketBaseClient] = None,
) -> Dict[str, Any]:
    """Create a consistent, verified, compressed, AES-256-GCM encrypted SQLite recovery bundle,
    store it locally, upload to private PocketBase collection `lvt_database_backups` (or stage locally
    if PocketBase is offline), and mirror to optional 3rd destination if configured.
    """
    lock = _source_locks["sqlite"]
    if not lock.acquire(blocking=False):
        return {"status": "skipped", "reason": "backup_already_running"}

    try:
        cfg = get_backup_config(db)
        db_path = get_sqlite_db_path()
        if not os.path.exists(db_path):
            raise FileNotFoundError(f"SQLite database not found at {db_path}")

        fp = compute_sqlite_change_fingerprint(db_path)
        last_fp = _get_sys_val(db, BACKUP_LAST_SQLITE_FP_KEY)
        if not force and trigger == "scheduled" and last_fp and last_fp == fp:
            # Verify there is at least one valid non-deleted backup before skipping
            existing_ok = db.scalar(
                select(BackupRecord.id).where(
                    BackupRecord.direction == "sqlite_to_pb",
                    BackupRecord.deleted_at.is_(None),
                    BackupRecord.verification_status == "verified",
                ).limit(1)
            )
            if existing_ok:
                _set_sys_val(db, BACKUP_LAST_SQLITE_AT_KEY, datetime.utcnow().isoformat())
                db.commit()
                return {"status": "skipped", "reason": "no_changes_detected", "fingerprint": fp}

        backup_dir = os.path.join(get_backup_root_dir(), "sqlite")
        os.makedirs(backup_dir, exist_ok=True)
        est_need = max(os.path.getsize(db_path) * 3, 4 * 1024 * 1024)
        disk_chk = check_disk_space_available(backup_dir, est_need, cfg["min_free_disk_mb"])
        if not disk_chk["ok"]:
            record_backup_audit(
                db,
                action="backup_suspended_low_disk",
                actor=actor,
                status="error",
                detail={"direction": "sqlite_to_pb", **disk_chk},
            )
            raise InsufficientDiskSpaceError(
                f"Insufficient local disk space ({disk_chk['free_bytes'] // (1024*1024)} MB free; "
                f"reserve {cfg['min_free_disk_mb']} MB). Suspended without deleting existing backups."
            )

        now = datetime.utcnow()
        uid = f"sqlite-{now.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
        local_enc_path = os.path.join(backup_dir, f"{uid}.lvtbak")

        with tempfile.TemporaryDirectory(prefix="lvtoj-snap-") as tmpdir:
            snap_db_path = os.path.join(tmpdir, "oj.db")
            snap_info = create_consistent_sqlite_snapshot(db_path, snap_db_path)
            db_sha256 = sha256_file(snap_db_path)

            asset_dirs = discover_external_asset_dirs()
            asset_files: List[Dict[str, Any]] = []

            tar_path = os.path.join(tmpdir, f"{uid}.tar.gz")
            with tarfile.open(tar_path, "w:gz", compresslevel=6) as tf:
                tf.add(snap_db_path, arcname="oj.db")
                for prefix, ap in asset_dirs:
                    for root, dirs, files in os.walk(ap):
                        dirs[:] = sorted(d for d in dirs if not _is_excluded_asset_path(d))
                        for fname in sorted(files):
                            full_p = os.path.join(root, fname)
                            rel = os.path.relpath(full_p, ap).replace("\\", "/")
                            if _is_excluded_asset_path(rel) or os.path.islink(full_p):
                                continue
                            arc = f"assets/{prefix}/{rel}"
                            tf.add(full_p, arcname=arc)
                            asset_files.append({
                                "arcname": arc,
                                "source_dir": ap,
                                "rel_path": rel,
                                "size_bytes": os.path.getsize(full_p),
                                "sha256": sha256_file(full_p),
                            })

                manifest = {
                    "format_version": "lvtoj-backup-v1",
                    "backup_id": uid,
                    "direction": "sqlite_to_pb",
                    "source_instance": get_instance_name(),
                    "database_engine": "sqlite",
                    "sqlite_version": sqlite3.sqlite_version,
                    "backup_type": "pre_restore" if trigger == "pre_restore" else ("manual" if trigger == "manual" else "scheduled"),
                    "created_at": now.isoformat() + "Z",
                    "schema_version": snap_info["schema_version"],
                    "db_sha256": db_sha256,
                    "original_size_bytes": snap_info["size_bytes"],
                    "integrity_ok": snap_info["integrity_ok"],
                    "fk_check_ok": snap_info["fk_check_ok"],
                    "fk_violations_count": snap_info["fk_violations_count"],
                    "row_counts": snap_info["row_counts"],
                    "tables": snap_info["tables"],
                    "includes_external_assets": len(asset_files) > 0,
                    "external_assets": asset_files,
                    "secrets_excluded": True,
                }
                manifest_path = os.path.join(tmpdir, "manifest.json")
                with open(manifest_path, "w", encoding="utf-8") as mf:
                    json.dump(manifest, mf, ensure_ascii=False, indent=2)
                tf.add(manifest_path, arcname="manifest.json")

            enc_info = encrypt_file_stream(tar_path, local_enc_path)

            # Verify local encrypted artifact round-trip decrypt checksum immediately
            verify_tar_path = os.path.join(tmpdir, "verify.tar.gz")
            dec_info = decrypt_file_stream(local_enc_path, verify_tar_path)
            if dec_info["sha256_plaintext"] != enc_info["sha256_plaintext"]:
                raise RuntimeError("Encrypted backup self-verification checksum mismatch")

        # Optional 3rd destination mirror
        secondary_loc = None
        sec_dir = (cfg.get("secondary_backup_dir") or "").strip()
        if sec_dir:
            try:
                sec_sub = os.path.join(os.path.abspath(sec_dir), "sqlite")
                os.makedirs(sec_sub, exist_ok=True)
                sec_dst = os.path.join(sec_sub, f"{uid}.lvtbak")
                shutil.copy2(local_enc_path, sec_dst)
                if sha256_file(sec_dst) != enc_info["sha256_encrypted"]:
                    os.remove(sec_dst)
                    raise RuntimeError("Secondary mirror checksum mismatch")
                secondary_loc = sec_dst
            except Exception as sec_err:
                record_backup_audit(
                    db,
                    action="secondary_mirror_warning",
                    actor=actor,
                    backup_uid=uid,
                    status="warning",
                    detail={"error": str(sec_err)},
                    commit=False,
                )

        # Create persistent BackupRecord
        rec = BackupRecord(
            backup_uid=uid,
            direction="sqlite_to_pb",
            source_engine="sqlite",
            backup_type=manifest["backup_type"],
            status="staged_local",
            schema_version=snap_info["schema_version"],
            db_change_fingerprint=fp,
            original_size_bytes=snap_info["size_bytes"],
            compressed_size_bytes=enc_info["plaintext_size"],
            encrypted_size_bytes=enc_info["encrypted_size"],
            sha256_plaintext=enc_info["sha256_plaintext"],
            sha256_encrypted=enc_info["sha256_encrypted"],
            encryption_meta_json=json.dumps(enc_info["encryption_meta"]),
            manifest_json=json.dumps(manifest, ensure_ascii=False),
            local_path=local_enc_path,
            secondary_location=secondary_loc,
            verification_status="verified",
            verification_detail="Local SQLite integrity_check=ok + AEAD round-trip verified",
            integrity_ok=snap_info["integrity_ok"],
            fk_check_ok=snap_info["fk_check_ok"],
            includes_external_assets=len(asset_files) > 0,
            retention_tier="pinned" if trigger == "pre_restore" else "hourly",
            is_protected=(trigger == "pre_restore"),
            created_by=actor.id if actor else None,
            created_at=now,
            verified_at=datetime.utcnow(),
        )
        db.add(rec)
        _set_sys_val(db, BACKUP_LAST_SQLITE_AT_KEY, now.isoformat())
        _set_sys_val(db, BACKUP_LAST_SQLITE_FP_KEY, fp)
        db.commit()
        db.refresh(rec)

        # Attempt upload to PocketBase if enabled
        upload_error = None
        pb = pb_client or _make_pb_backup_client()
        if cfg.get("sqlite_to_pb_enabled", True) and pb.enabled:
            try:
                _upload_record_to_pocketbase(db, rec, pb)
            except Exception as exc:
                upload_error = str(exc)
                # Leave safely staged locally and enqueue retry upload job
                enqueue_backup_job(
                    db,
                    direction="upload_staged",
                    trigger="retry",
                    backup_record_id=rec.id,
                    requested_by=actor.id if actor else None,
                )

        record_backup_audit(
            db,
            action="sqlite_backup_created",
            actor=actor,
            backup_uid=uid,
            status="ok" if not upload_error else "staged_local",
            detail={
                "trigger": trigger,
                "status": rec.status,
                "original_size_bytes": rec.original_size_bytes,
                "encrypted_size_bytes": rec.encrypted_size_bytes,
                "pb_record_id": rec.pb_record_id,
                "upload_error": upload_error,
            },
        )
        return {
            "status": rec.status,
            "backup_uid": rec.backup_uid,
            "record_id": rec.id,
            "pb_record_id": rec.pb_record_id,
            "upload_error": upload_error,
            "integrity_ok": rec.integrity_ok,
            "fk_check_ok": rec.fk_check_ok,
            "encrypted_size_bytes": rec.encrypted_size_bytes,
        }
    finally:
        lock.release()


def _upload_record_to_pocketbase(db: Session, rec: BackupRecord, pb: PocketBaseClient) -> None:
    """Upload a locally staged encrypted SQLite backup to PocketBase `lvt_database_backups` and verify it."""
    if not rec.local_path or not os.path.exists(rec.local_path):
        raise FileNotFoundError(f"Staged local backup missing: {rec.local_path}")

    col_name = config.POCKETBASE_BACKUP_COLLECTION
    pb.ensure_backup_collection(col_name)
    fields = {
        "backup_id": rec.backup_uid,
        "source_instance": get_instance_name(),
        "database_engine": rec.source_engine,
        "backup_type": rec.backup_type,
        "created_timestamp": (rec.created_at.isoformat() + "Z") if rec.created_at else "",
        "schema_version": rec.schema_version,
        "original_size": rec.original_size_bytes,
        "compressed_size": rec.compressed_size_bytes,
        "encrypted_size": rec.encrypted_size_bytes,
        "sha256_checksum": rec.sha256_plaintext,
        "sha256_encrypted": rec.sha256_encrypted,
        "encryption_meta": rec.encryption_meta_json or "",
        "verification_status": "verified",
        "manifest_json": rec.manifest_json or "",
    }
    created = pb.upload_backup_record(
        col_name,
        fields,
        rec.local_path,
        os.path.basename(rec.local_path),
    )
    pb_rec_id = created.get("id")
    pb_fname = created.get("backup_file")
    if isinstance(pb_fname, list):
        pb_fname = pb_fname[0] if pb_fname else ""
    if not pb_rec_id or not pb_fname:
        raise RuntimeError("PocketBase upload response missing record id or backup_file")

    # Verify uploaded artifact by streaming download & comparing SHA-256 against local encrypted artifact
    with tempfile.NamedTemporaryFile(suffix=".lvtbak", delete=False) as tmp:
        tmp_dl = tmp.name
    try:
        pb.download_backup_file_stream(col_name, pb_rec_id, pb_fname, tmp_dl)
        remote_sha = sha256_file(tmp_dl)
        if remote_sha != rec.sha256_encrypted:
            try:
                pb.delete_backup_record(col_name, pb_rec_id)
            except Exception:
                pass
            raise RuntimeError(f"Uploaded PocketBase artifact checksum mismatch ({remote_sha[:12]} != {rec.sha256_encrypted[:12]})")
    finally:
        if os.path.exists(tmp_dl):
            os.remove(tmp_dl)

    rec.pb_record_id = pb_rec_id
    rec.pb_file_name = pb_fname
    rec.status = "verified"
    rec.uploaded_at = datetime.utcnow()
    rec.verified_at = datetime.utcnow()
    rec.verification_status = "verified"
    rec.verification_detail = "Uploaded to PocketBase and remote SHA-256 download verified"
    db.commit()


def run_upload_staged_backups(
    db: Session,
    *,
    backup_record_id: Optional[int] = None,
    pb_client: Optional[PocketBaseClient] = None,
) -> Dict[str, Any]:
    """Upload locally staged SQLite backups once PocketBase comes back online."""
    pb = pb_client or _make_pb_backup_client()
    if not pb.enabled:
        return {"uploaded": 0, "skipped": "pocketbase_not_configured"}

    stmt = select(BackupRecord).where(
        BackupRecord.direction == "sqlite_to_pb",
        BackupRecord.status == "staged_local",
        BackupRecord.deleted_at.is_(None),
    )
    if backup_record_id is not None:
        stmt = stmt.where(BackupRecord.id == backup_record_id)
    records = list(db.scalars(stmt.order_by(BackupRecord.created_at.asc())).all())
    uploaded = 0
    errors = []
    for rec in records:
        if not rec.local_path or not os.path.exists(rec.local_path):
            continue
        try:
            _upload_record_to_pocketbase(db, rec, pb)
            uploaded += 1
            record_backup_audit(
                db,
                action="staged_backup_uploaded",
                backup_uid=rec.backup_uid,
                detail={"pb_record_id": rec.pb_record_id},
            )
        except Exception as e:
            errors.append({"backup_uid": rec.backup_uid, "error": str(e)})
    if errors and uploaded == 0:
        raise RuntimeError(f"Failed uploading staged backups: {errors[0]['error']}")
    return {"uploaded": uploaded, "errors": errors}


# ---------------------------------------------------------------------------
# Direction B: PocketBase -> Encrypted Local Backup (Streaming)
# ---------------------------------------------------------------------------
def run_pb_to_local_backup(
    db: Session,
    *,
    trigger: str = "scheduled",
    force: bool = False,
    actor: Optional[User] = None,
    pb_client: Optional[PocketBaseClient] = None,
) -> Dict[str, Any]:
    """Create and retrieve a consistent PocketBase backup via `/api/backups`, verify ZIP integrity,
    stream-encrypt with AES-256-GCM into `<BACKUP_LOCAL_DIR>/pocketbase/`, and clean up temp files.
    """
    lock = _source_locks["pocketbase"]
    if not lock.acquire(blocking=False):
        return {"status": "skipped", "reason": "backup_already_running"}

    created_remote_key: Optional[str] = None
    pb = pb_client or _make_pb_backup_client()
    try:
        if not pb.enabled:
            raise RuntimeError("PocketBase credentials are not configured")

        cfg = get_backup_config(db)
        backup_dir = os.path.join(get_backup_root_dir(), "pocketbase")
        os.makedirs(backup_dir, exist_ok=True)

        # Estimate size from existing PB backups before downloading (avoid exhausting VPS disk!)
        existing_bks = pb.list_pb_backups()
        est_pb_size = max([int(b.get("size", 0)) for b in existing_bks], default=16 * 1024 * 1024)
        # Need ~2.1x space transiently (temp downloaded zip + final encrypted .lvtbak)
        required_bytes = int(est_pb_size * 2.2) + 8 * 1024 * 1024
        disk_chk = check_disk_space_available(backup_dir, required_bytes, cfg["min_free_disk_mb"])
        if not disk_chk["ok"]:
            record_backup_audit(
                db,
                action="backup_suspended_low_disk",
                actor=actor,
                status="error",
                detail={"direction": "pb_to_local", **disk_chk},
            )
            raise InsufficientDiskSpaceError(
                f"Insufficient local disk space for PocketBase backup "
                f"(need ~{required_bytes // (1024*1024)} MB + {cfg['min_free_disk_mb']} MB reserve; "
                f"{disk_chk['free_bytes'] // (1024*1024)} MB free)."
            )

        now = datetime.utcnow()
        uid = f"pb-{now.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
        pb_zip_key = f"lvtoj_pb_{now.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}.zip"
        pb.create_pb_backup(pb_zip_key)
        created_remote_key = pb_zip_key

        local_enc_path = os.path.join(backup_dir, f"{uid}.lvtbak")
        with tempfile.TemporaryDirectory(prefix="lvtoj-pb-snap-") as tmpdir:
            raw_zip_path = os.path.join(tmpdir, pb_zip_key)
            downloaded_bytes = pb.download_pb_backup_stream(pb_zip_key, raw_zip_path)

            # Verify PocketBase ZIP consistency before encrypting
            with zipfile.ZipFile(raw_zip_path, "r") as zf:
                bad_member = zf.testzip()
                if bad_member is not None:
                    raise RuntimeError(f"Downloaded PocketBase backup ZIP corrupted at member {bad_member!r}")
                zip_members = zf.namelist()

            enc_info = encrypt_file_stream(raw_zip_path, local_enc_path)

            # Check if identical to previous PB backup when scheduled (no change)
            last_pb_fp = _get_sys_val(db, BACKUP_LAST_PB_KEY_KEY)
            if not force and trigger == "scheduled" and last_pb_fp and last_pb_fp == enc_info["sha256_plaintext"]:
                os.remove(local_enc_path)
                _set_sys_val(db, BACKUP_LAST_PB_AT_KEY, now.isoformat())
                db.commit()
                return {"status": "skipped", "reason": "no_changes_detected"}

            # Verify encrypted stream checksum by reading back encrypted file hash
            if sha256_file(local_enc_path) != enc_info["sha256_encrypted"]:
                raise RuntimeError("Local encrypted PocketBase backup hash mismatch")

        manifest = {
            "format_version": "lvtoj-pb-backup-v1",
            "backup_id": uid,
            "direction": "pb_to_local",
            "source_instance": pb.base_url,
            "database_engine": "pocketbase",
            "backup_type": "manual" if trigger == "manual" else "scheduled",
            "created_at": now.isoformat() + "Z",
            "pb_backup_key": pb_zip_key,
            "original_size_bytes": downloaded_bytes,
            "zip_members_count": len(zip_members),
            "zip_members_sample": zip_members[:20],
        }

        secondary_loc = None
        sec_dir = (cfg.get("secondary_backup_dir") or "").strip()
        if sec_dir:
            try:
                sec_sub = os.path.join(os.path.abspath(sec_dir), "pocketbase")
                os.makedirs(sec_sub, exist_ok=True)
                sec_dst = os.path.join(sec_sub, f"{uid}.lvtbak")
                shutil.copy2(local_enc_path, sec_dst)
                if sha256_file(sec_dst) != enc_info["sha256_encrypted"]:
                    os.remove(sec_dst)
                    raise RuntimeError("Secondary mirror checksum mismatch")
                secondary_loc = sec_dst
            except Exception:
                pass

        rec = BackupRecord(
            backup_uid=uid,
            direction="pb_to_local",
            source_engine="pocketbase",
            backup_type=manifest["backup_type"],
            status="verified",
            schema_version="pocketbase-v0.23+",
            db_change_fingerprint=enc_info["sha256_plaintext"],
            original_size_bytes=downloaded_bytes,
            compressed_size_bytes=downloaded_bytes,
            encrypted_size_bytes=enc_info["encrypted_size"],
            sha256_plaintext=enc_info["sha256_plaintext"],
            sha256_encrypted=enc_info["sha256_encrypted"],
            encryption_meta_json=json.dumps(enc_info["encryption_meta"]),
            manifest_json=json.dumps(manifest, ensure_ascii=False),
            local_path=local_enc_path,
            pb_backup_key=pb_zip_key,
            secondary_location=secondary_loc,
            verification_status="verified",
            verification_detail=f"PocketBase ZIP verified ({len(zip_members)} entries) + AES-256-GCM encrypted",
            integrity_ok=True,
            fk_check_ok=True,
            includes_external_assets=True,
            retention_tier="daily",
            created_by=actor.id if actor else None,
            created_at=now,
            verified_at=datetime.utcnow(),
        )
        db.add(rec)
        _set_sys_val(db, BACKUP_LAST_PB_AT_KEY, now.isoformat())
        _set_sys_val(db, BACKUP_LAST_PB_KEY_KEY, enc_info["sha256_plaintext"])
        db.commit()
        db.refresh(rec)

        record_backup_audit(
            db,
            action="pb_backup_created",
            actor=actor,
            backup_uid=uid,
            detail={
                "trigger": trigger,
                "pb_backup_key": pb_zip_key,
                "original_size_bytes": downloaded_bytes,
                "encrypted_size_bytes": rec.encrypted_size_bytes,
            },
        )
        return {
            "status": rec.status,
            "backup_uid": rec.backup_uid,
            "record_id": rec.id,
            "pb_backup_key": pb_zip_key,
            "encrypted_size_bytes": rec.encrypted_size_bytes,
        }
    finally:
        # Clean up temporary server-side PB zip created for this transfer so PocketBase disk stays tidy
        if created_remote_key:
            try:
                pb.delete_pb_backup(created_remote_key)
            except Exception:
                pass
        lock.release()


# ---------------------------------------------------------------------------
# Artifact Retrieval, Verification, & Deletion
# ---------------------------------------------------------------------------
def ensure_local_encrypted_artifact(
    rec: BackupRecord,
    *,
    dest_dir: Optional[str] = None,
    pb_client: Optional[PocketBaseClient] = None,
) -> str:
    """Return path to local encrypted artifact, downloading from PocketBase if missing locally."""
    if rec.local_path and os.path.exists(rec.local_path):
        return rec.local_path
    if rec.secondary_location and os.path.exists(rec.secondary_location):
        return rec.secondary_location
    if rec.pb_record_id and rec.pb_file_name:
        pb = pb_client or _make_pb_backup_client()
        target_dir = dest_dir or os.path.join(get_backup_root_dir(), "sqlite")
        os.makedirs(target_dir, exist_ok=True)
        out_path = os.path.join(target_dir, f"{_validate_backup_uid(rec.backup_uid)}.lvtbak")
        pb.download_backup_file_stream(config.POCKETBASE_BACKUP_COLLECTION, rec.pb_record_id, rec.pb_file_name, out_path)
        return out_path
    raise FileNotFoundError(f"Encrypted artifact for {rec.backup_uid} is unavailable locally and remotely")


def verify_backup_record(
    db: Session,
    backup_uid: str,
    *,
    actor: Optional[User] = None,
    pb_client: Optional[PocketBaseClient] = None,
) -> Dict[str, Any]:
    """Verify checksum, AEAD decryption, archive structure, and DB integrity of a backup."""
    uid = _validate_backup_uid(backup_uid)
    rec = db.scalar(select(BackupRecord).where(BackupRecord.backup_uid == uid))
    if not rec or rec.deleted_at is not None:
        raise ValueError(f"Backup {uid} not found")

    try:
        with tempfile.TemporaryDirectory(prefix="lvtoj-verify-") as tmpdir:
            enc_path = ensure_local_encrypted_artifact(rec, dest_dir=tmpdir, pb_client=pb_client)
            actual_enc_sha = sha256_file(enc_path)
            if rec.sha256_encrypted and actual_enc_sha != rec.sha256_encrypted:
                raise BackupSecurityError(
                    f"Encrypted file checksum mismatch ({actual_enc_sha[:12]} != {rec.sha256_encrypted[:12]})"
                )

            dec_path = os.path.join(tmpdir, "decrypted.bin")
            dec_info = decrypt_file_stream(enc_path, dec_path)
            if rec.sha256_plaintext and dec_info["sha256_plaintext"] != rec.sha256_plaintext:
                raise BackupSecurityError(
                    f"Decrypted payload checksum mismatch ({dec_info['sha256_plaintext'][:12]} != {rec.sha256_plaintext[:12]})"
                )

            detail = ""
            if rec.direction == "sqlite_to_pb":
                ext_dir = os.path.join(tmpdir, "extracted")
                safe_extract_tar_gz(dec_path, ext_dir)
                db_file = os.path.join(ext_dir, "oj.db")
                if not os.path.exists(db_file):
                    raise ValueError("Recovery bundle missing oj.db")
                snap_info = inspect_sqlite_snapshot(db_file)
                if not snap_info["integrity_ok"]:
                    raise ValueError(f"SQLite integrity_check failed: {snap_info['integrity_detail']}")
                if snap_info["missing_required_tables"]:
                    raise ValueError(f"Incompatible schema; missing tables: {snap_info['missing_required_tables']}")
                rec.integrity_ok = True
                rec.fk_check_ok = snap_info["fk_check_ok"]
                detail = f"Verified AEAD + SHA-256 + SQLite integrity_check=ok ({len(snap_info['tables'])} tables)"
            else:
                with zipfile.ZipFile(dec_path, "r") as zf:
                    bad = zf.testzip()
                    if bad is not None:
                        raise ValueError(f"PocketBase ZIP corrupted at {bad!r}")
                    detail = f"Verified AEAD + SHA-256 + PocketBase ZIP ({len(zf.namelist())} entries)"

        rec.verification_status = "verified"
        rec.verification_detail = detail
        rec.verified_at = datetime.utcnow()
        db.commit()
        record_backup_audit(db, action="backup_verified", actor=actor, backup_uid=uid, status="ok", detail={"detail": detail})
        return {"backup_uid": uid, "verified": True, "detail": detail}
    except Exception as e:
        rec.verification_status = "failed"
        rec.verification_detail = str(e)
        db.commit()
        record_backup_audit(db, action="backup_verify_failed", actor=actor, backup_uid=uid, status="error", detail={"error": str(e)})
        return {"backup_uid": uid, "verified": False, "detail": str(e)}


# ---------------------------------------------------------------------------
# GFS Retention Policy & Storage Quota Cleanup (Never Delete Last Known-Good!)
# ---------------------------------------------------------------------------
def _assign_gfs_keep_ids(records: List[BackupRecord], cfg: Dict[str, Any], now: datetime) -> set[int]:
    """Return record IDs that MUST be kept under GFS retention + pinned/last-good invariants."""
    keep: set[int] = set()
    if not records:
        return keep

    # 1. Always protect pinned/protected backups AND the most recent verified backup (last known-good!)
    for r in records:
        if r.is_protected or r.retention_tier == "pinned":
            keep.add(r.id)
    verified_recs = [r for r in records if r.verification_status == "verified"]
    if verified_recs:
        keep.add(verified_recs[0].id)  # records are sorted newest-first

    hourly_cutoff = now - timedelta(hours=int(cfg["retain_hourly_hours"]))
    daily_cutoff = now - timedelta(days=int(cfg["retain_daily_days"]))
    weekly_cutoff = now - timedelta(weeks=int(cfg["retain_weekly_weeks"]))

    seen_hours = set()
    seen_days = set()
    seen_weeks = set()

    for r in records:
        ts = r.created_at or now
        if ts >= hourly_cutoff:
            hk = ts.strftime("%Y-%m-%d-%H")
            if hk not in seen_hours:
                seen_hours.add(hk)
                keep.add(r.id)
        if ts >= daily_cutoff:
            dk = ts.strftime("%Y-%m-%d")
            if dk not in seen_days:
                seen_days.add(dk)
                keep.add(r.id)
        if ts >= weekly_cutoff:
            iso = ts.isocalendar()
            wk = f"{iso[0]}-W{iso[1]:02d}"
            if wk not in seen_weeks:
                seen_weeks.add(wk)
                keep.add(r.id)

    return keep


def _delete_single_backup_artifact(
    db: Session,
    rec: BackupRecord,
    *,
    delete_remote: bool = True,
    pb_client: Optional[PocketBaseClient] = None,
) -> None:
    if rec.local_path and os.path.exists(rec.local_path):
        try:
            os.remove(rec.local_path)
        except Exception:
            pass
    if delete_remote and rec.pb_record_id:
        pb = pb_client or _make_pb_backup_client()
        if pb.enabled:
            try:
                pb.delete_backup_record(config.POCKETBASE_BACKUP_COLLECTION, rec.pb_record_id)
            except Exception:
                pass
    rec.status = "deleted"
    rec.deleted_at = datetime.utcnow()


def delete_backup_safely(
    db: Session,
    backup_uid: str,
    *,
    actor: Optional[User] = None,
    pb_client: Optional[PocketBaseClient] = None,
) -> Dict[str, Any]:
    """Delete a single backup record while refusing to delete protected or last known-good backup."""
    uid = _validate_backup_uid(backup_uid)
    rec = db.scalar(select(BackupRecord).where(BackupRecord.backup_uid == uid, BackupRecord.deleted_at.is_(None)))
    if not rec:
        raise ValueError(f"Backup {uid} not found")
    if rec.is_protected:
        raise PermissionError(f"Backup {uid} is protected and cannot be deleted")

    other_verified = db.scalar(
        select(func.count(BackupRecord.id)).where(
            BackupRecord.direction == rec.direction,
            BackupRecord.deleted_at.is_(None),
            BackupRecord.verification_status == "verified",
            BackupRecord.id != rec.id,
        )
    ) or 0
    if rec.verification_status == "verified" and other_verified == 0:
        raise PermissionError("Refusing to delete the last known-good verified backup")

    _delete_single_backup_artifact(db, rec, delete_remote=True, pb_client=pb_client)
    db.commit()
    record_backup_audit(db, action="backup_deleted", actor=actor, backup_uid=uid)
    return {"deleted": True, "backup_uid": uid}


def run_retention_cleanup(
    db: Session,
    *,
    actor: Optional[User] = None,
    pb_client: Optional[PocketBaseClient] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Apply GFS retention + local/remote storage quota enforcement.
    NEVER deletes the last known-good verified backup for any direction.
    """
    cfg = get_backup_config(db)
    ref_now = now or datetime.utcnow()
    deleted_uids: List[str] = []

    # 1. Retention pruning per direction
    for direction in ("sqlite_to_pb", "pb_to_local"):
        recs = list(
            db.scalars(
                select(BackupRecord)
                .where(BackupRecord.direction == direction, BackupRecord.deleted_at.is_(None))
                .order_by(BackupRecord.created_at.desc(), BackupRecord.id.desc())
            ).all()
        )
        keep_ids = _assign_gfs_keep_ids(recs, cfg, ref_now)
        for r in recs:
            if r.id not in keep_ids:
                _delete_single_backup_artifact(db, r, delete_remote=True, pb_client=pb_client)
                deleted_uids.append(r.backup_uid)

    db.commit()

    # 2. Local storage quota enforcement (oldest non-last-good, non-protected first)
    max_local_bytes = int(cfg["max_local_storage_mb"]) * 1024 * 1024
    active_local = list(
        db.scalars(
            select(BackupRecord)
            .where(BackupRecord.deleted_at.is_(None), BackupRecord.local_path.is_not(None))
            .order_by(BackupRecord.created_at.asc(), BackupRecord.id.asc())
        ).all()
    )
    # Identify last known-good per direction
    last_good_ids = set()
    for direction in ("sqlite_to_pb", "pb_to_local"):
        lg = db.scalar(
            select(BackupRecord.id)
            .where(
                BackupRecord.direction == direction,
                BackupRecord.deleted_at.is_(None),
                BackupRecord.verification_status == "verified",
            )
            .order_by(BackupRecord.created_at.desc(), BackupRecord.id.desc())
            .limit(1)
        )
        if lg is not None:
            last_good_ids.add(lg)

    total_local = sum(
        os.path.getsize(r.local_path) for r in active_local if r.local_path and os.path.exists(r.local_path)
    )
    for r in active_local:
        if total_local <= max_local_bytes:
            break
        if r.id in last_good_ids or r.is_protected:
            continue
        fsize = os.path.getsize(r.local_path) if r.local_path and os.path.exists(r.local_path) else 0
        # If uploaded to PocketBase, we can free local disk while keeping remote record; else delete record
        if r.pb_record_id and r.local_path and os.path.exists(r.local_path):
            os.remove(r.local_path)
            r.local_path = None
        else:
            _delete_single_backup_artifact(db, r, delete_remote=False, pb_client=pb_client)
            deleted_uids.append(r.backup_uid)
        total_local = max(0, total_local - fsize)

    # 3. Remote PocketBase storage quota enforcement
    max_remote_bytes = int(cfg["max_remote_storage_mb"]) * 1024 * 1024
    active_remote = list(
        db.scalars(
            select(BackupRecord)
            .where(BackupRecord.deleted_at.is_(None), BackupRecord.pb_record_id.is_not(None))
            .order_by(BackupRecord.created_at.asc(), BackupRecord.id.asc())
        ).all()
    )
    total_remote = sum(int(r.encrypted_size_bytes or 0) for r in active_remote)
    for r in active_remote:
        if total_remote <= max_remote_bytes:
            break
        if r.id in last_good_ids or r.is_protected:
            continue
        _delete_single_backup_artifact(db, r, delete_remote=True, pb_client=pb_client)
        deleted_uids.append(r.backup_uid)
        total_remote = max(0, total_remote - int(r.encrypted_size_bytes or 0))

    db.commit()
    if deleted_uids:
        record_backup_audit(
            db,
            action="retention_cleanup",
            actor=actor,
            detail={"deleted_count": len(deleted_uids), "deleted_uids": deleted_uids[:30]},
        )
    return {
        "deleted_count": len(deleted_uids),
        "deleted_uids": deleted_uids,
        "local_storage_bytes": total_local,
        "remote_storage_bytes": total_remote,
    }


# ---------------------------------------------------------------------------
# Safe Staged Restoration, Preview, Atomic Production Swap & Auto-Rollback
# ---------------------------------------------------------------------------
def stage_and_preview_restore(
    db: Session,
    backup_uid: str,
    *,
    actor: Optional[User] = None,
    pb_client: Optional[PocketBaseClient] = None,
) -> Dict[str, Any]:
    """Download, decrypt, verify, and restore backup into an isolated staging directory.
    Runs PRAGMA integrity_check, PRAGMA foreign_key_check, schema compatibility,
    and application-level invariants without touching the live production database.
    """
    uid = _validate_backup_uid(backup_uid)
    rec = db.scalar(select(BackupRecord).where(BackupRecord.backup_uid == uid, BackupRecord.deleted_at.is_(None)))
    if not rec:
        raise ValueError(f"Backup {uid} not found")

    staging_root = os.path.join(get_backup_root_dir(), "staging")
    os.makedirs(staging_root, exist_ok=True)
    stage_id = f"stage-{uid}-{secrets.token_hex(3)}"
    stage_dir = os.path.join(staging_root, stage_id)
    os.makedirs(stage_dir, exist_ok=True)

    enc_path = ensure_local_encrypted_artifact(rec, dest_dir=stage_dir, pb_client=pb_client)
    actual_enc_sha = sha256_file(enc_path)
    if rec.sha256_encrypted and actual_enc_sha != rec.sha256_encrypted:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise BackupSecurityError("Backup encrypted checksum mismatch; refusing to stage")

    dec_path = os.path.join(stage_dir, "decrypted.payload")
    dec_info = decrypt_file_stream(enc_path, dec_path)
    if rec.sha256_plaintext and dec_info["sha256_plaintext"] != rec.sha256_plaintext:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise BackupSecurityError("Backup plaintext checksum mismatch; refusing to stage")

    if rec.direction == "pb_to_local":
        with zipfile.ZipFile(dec_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
                raise ValueError(f"PocketBase backup ZIP corrupted at {bad!r}")
            members = zf.namelist()
        preview = {
            "backup_uid": uid,
            "direction": "pb_to_local",
            "staging_dir": stage_dir,
            "checksum_ok": True,
            "integrity_ok": True,
            "zip_members_count": len(members),
            "pb_backup_key": rec.pb_backup_key,
            "can_apply": bool(rec.pb_backup_key),
            "warnings": [
                "PocketBase restoration invokes PocketBase's native `/api/backups/{key}/restore` API and never writes `pb_data/data.db` directly."
            ],
        }
        record_backup_audit(db, action="restore_staged", actor=actor, backup_uid=uid, detail={"stage_id": stage_id})
        return preview

    # SQLite recovery bundle staging
    extracted_dir = os.path.join(stage_dir, "bundle")
    safe_extract_tar_gz(dec_path, extracted_dir)
    staged_db = os.path.join(extracted_dir, "oj.db")
    if not os.path.exists(staged_db):
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise ValueError("Recovery bundle does not contain oj.db")

    snap_info = inspect_sqlite_snapshot(staged_db)
    live_info = inspect_sqlite_snapshot(get_sqlite_db_path())

    manifest = {}
    manifest_path = os.path.join(extracted_dir, "manifest.json")
    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as mf:
            manifest = json.load(mf)

    # Validate application-level invariants on staged DB
    invariants_ok = True
    warnings: List[str] = []
    if not snap_info["integrity_ok"]:
        invariants_ok = False
        warnings.append(f"PRAGMA integrity_check failed: {snap_info['integrity_detail']}")
    if snap_info["missing_required_tables"]:
        invariants_ok = False
        warnings.append(f"Schema incompatible: missing required tables {snap_info['missing_required_tables']}")
    if not snap_info["fk_check_ok"]:
        warnings.append(f"PRAGMA foreign_key_check reported {snap_info['fk_violations_count']} violation(s)")

    # Check admin user exists in staged DB
    conn = sqlite3.connect(staged_db, timeout=10)
    try:
        admin_cnt = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0] if "users" in snap_info["tables"] else 0
    finally:
        conn.close()
    if admin_cnt == 0:
        warnings.append("No admin user found in backup snapshot")

    if rec.created_at and (datetime.utcnow() - rec.created_at) > timedelta(hours=1):
        warnings.append(
            f"Backup snapshot is from {rec.created_at.isoformat()}Z; restoring will revert changes made after that time."
        )

    preview = {
        "backup_uid": uid,
        "direction": "sqlite_to_pb",
        "staging_dir": stage_dir,
        "checksum_ok": True,
        "integrity_ok": snap_info["integrity_ok"],
        "fk_check_ok": snap_info["fk_check_ok"],
        "schema_compatible": len(snap_info["missing_required_tables"]) == 0,
        "schema_version": snap_info["schema_version"],
        "live_schema_version": live_info["schema_version"],
        "staged_row_counts": snap_info["row_counts"],
        "live_row_counts": live_info["row_counts"],
        "admin_users_in_backup": int(admin_cnt),
        "external_assets_count": len(manifest.get("external_assets", [])),
        "can_apply": invariants_ok,
        "warnings": warnings,
    }
    record_backup_audit(
        db,
        action="restore_staged",
        actor=actor,
        backup_uid=uid,
        detail={
            "stage_id": stage_id,
            "can_apply": invariants_ok,
            "staged_counts": snap_info["row_counts"],
        },
    )
    return preview


def _atomic_sqlite_replace(src_db_path: str, dest_db_path: str) -> None:
    """Replace `dest_db_path` atomically from verified `src_db_path` after connections are closed,
    handling WAL/SHM cleanly through SQLite's own lifecycle.
    """
    engine.dispose()
    # Copy verified snapshot into live DB using SQLite Online Backup API (safe even with WAL!)
    src = sqlite3.connect(src_db_path, timeout=30)
    dst = sqlite3.connect(dest_db_path, timeout=30)
    try:
        src.execute("PRAGMA busy_timeout=30000")
        dst.execute("PRAGMA busy_timeout=30000")
        src.backup(dst)
        dst.commit()
        # Flush WAL cleanly into main DB file via SQLite's own checkpoint API
        try:
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass
    finally:
        dst.close()
        src.close()
    engine.dispose()


def apply_production_restore(
    db: Session,
    backup_uid: str,
    *,
    approve_production_restore: bool = False,
    confirmation_code: str = "",
    actor: Optional[User] = None,
    pb_client: Optional[PocketBaseClient] = None,
    post_swap_hook: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Execute an admin-approved production restore:
    1. Require explicit approval & matching confirmation code.
    2. Validate backup in isolated staging first.
    3. Create a mandatory verified `pre_restore` backup of live DB.
    4. Enter maintenance mode & close SQLAlchemy connections.
    5. Atomically restore SQLite DB + external assets.
    6. Verify live health (`PRAGMA integrity_check` + table invariants).
    7. Automatically roll back to `pre_restore` snapshot if ANY step fails!
    """
    uid = _validate_backup_uid(backup_uid)
    if not approve_production_restore or confirmation_code.strip() != uid:
        raise PermissionError(
            "Explicit admin approval (approve_production_restore=true) and matching confirmation_code (backup_uid) are required."
        )

    rec = db.scalar(select(BackupRecord).where(BackupRecord.backup_uid == uid, BackupRecord.deleted_at.is_(None)))
    if not rec:
        raise ValueError(f"Backup {uid} not found")

    if rec.direction == "pb_to_local":
        if not rec.pb_backup_key:
            raise ValueError("PocketBase backup key unavailable for native restoration")
        pb = pb_client or _make_pb_backup_client()
        pb.restore_pb_backup(rec.pb_backup_key)
        record_backup_audit(db, action="pb_restore_triggered", actor=actor, backup_uid=uid, detail={"pb_backup_key": rec.pb_backup_key})
        return {"restored": True, "direction": "pb_to_local", "pb_backup_key": rec.pb_backup_key}

    # Step 1-6: Isolate & validate in staging
    preview = stage_and_preview_restore(db, uid, actor=actor, pb_client=pb_client)
    if not preview.get("can_apply"):
        raise ValueError(f"Backup {uid} failed staging validation: {preview.get('warnings')}")

    stage_dir = preview["staging_dir"]
    staged_db = os.path.join(stage_dir, "bundle", "oj.db")
    manifest_path = os.path.join(stage_dir, "bundle", "manifest.json")
    manifest = {}
    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as mf:
            manifest = json.load(mf)

    # Step 9: Mandatory pre-restore safety backup
    pre_res = run_sqlite_to_pb_backup(db, trigger="pre_restore", force=True, actor=actor, pb_client=pb_client)
    pre_uid = pre_res.get("backup_uid")
    pre_rec = db.scalar(select(BackupRecord).where(BackupRecord.backup_uid == pre_uid)) if pre_uid else None
    pre_local_path = pre_rec.local_path if pre_rec else None

    # Capture BackupRecord snapshots for both target & pre_restore so the restored DB keeps full catalog visibility
    def _rec_dict(r: Optional[BackupRecord]) -> Optional[Dict[str, Any]]:
        if r is None:
            return None
        return {
            "backup_uid": r.backup_uid,
            "direction": r.direction,
            "source_engine": r.source_engine,
            "backup_type": r.backup_type,
            "status": r.status,
            "schema_version": r.schema_version,
            "db_change_fingerprint": r.db_change_fingerprint,
            "original_size_bytes": r.original_size_bytes,
            "compressed_size_bytes": r.compressed_size_bytes,
            "encrypted_size_bytes": r.encrypted_size_bytes,
            "sha256_plaintext": r.sha256_plaintext,
            "sha256_encrypted": r.sha256_encrypted,
            "encryption_meta_json": r.encryption_meta_json,
            "manifest_json": r.manifest_json,
            "local_path": r.local_path,
            "pb_record_id": r.pb_record_id,
            "pb_file_name": r.pb_file_name,
            "pb_backup_key": r.pb_backup_key,
            "secondary_location": r.secondary_location,
            "verification_status": r.verification_status,
            "verification_detail": r.verification_detail,
            "integrity_ok": r.integrity_ok,
            "fk_check_ok": r.fk_check_ok,
            "includes_external_assets": r.includes_external_assets,
            "retention_tier": r.retention_tier,
            "is_protected": r.is_protected,
            "created_at": r.created_at,
            "verified_at": r.verified_at,
            "uploaded_at": r.uploaded_at,
        }

    preserved_records = [x for x in (_rec_dict(rec), _rec_dict(pre_rec)) if x is not None]

    live_db_path = get_sqlite_db_path()
    # Keep a fast local temp copy of live DB for instant atomic rollback
    with tempfile.TemporaryDirectory(prefix="lvtoj-rollback-") as rb_dir:
        rb_db_path = os.path.join(rb_dir, "pre_restore.db")
        create_consistent_sqlite_snapshot(live_db_path, rb_db_path)

        # Step 10: Enter maintenance mode & release current ORM session
        set_maintenance_mode(True)
        try:
            db.close()
            _atomic_sqlite_replace(staged_db, live_db_path)

            # Restore external assets if included in bundle
            restored_assets = 0
            for item in manifest.get("external_assets", []):
                arc = item.get("arcname", "")
                src_dir = item.get("source_dir", "")
                rel = item.get("rel_path", "")
                if not arc or not src_dir or not rel:
                    continue
                if ".." in rel.replace("\\", "/").split("/") or os.path.isabs(rel):
                    raise BackupSecurityError(f"Blocked unsafe asset restore path: {rel!r}")
                src_asset = os.path.join(stage_dir, "bundle", arc)
                if os.path.exists(src_asset):
                    dst_asset = os.path.abspath(os.path.join(src_dir, rel))
                    if not dst_asset.startswith(os.path.abspath(src_dir) + os.sep):
                        raise BackupSecurityError(f"Asset destination escapes directory: {rel!r}")
                    os.makedirs(os.path.dirname(dst_asset), exist_ok=True)
                    shutil.copy2(src_asset, dst_asset)
                    restored_assets += 1

            # Optional test hook to verify automatic rollback on post-swap failure
            if post_swap_hook is not None:
                post_swap_hook()

            # Step 12: Verify restored DB health
            post_info = inspect_sqlite_snapshot(live_db_path)
            if not post_info["integrity_ok"] or post_info["missing_required_tables"]:
                raise RuntimeError("Post-restore health verification failed")

            # Record successful restore audit & preserve catalog entries for restored + pre_restore backups
            fresh = SessionLocal()
            try:
                for rd in preserved_records:
                    if not fresh.scalar(select(BackupRecord.id).where(BackupRecord.backup_uid == rd["backup_uid"])):
                        fresh.add(BackupRecord(**rd))
                fresh.commit()
                record_backup_audit(
                    fresh,
                    action="production_restore_applied",
                    actor=actor,
                    backup_uid=uid,
                    status="ok",
                    detail={
                        "pre_restore_backup_uid": pre_uid,
                        "restored_row_counts": post_info["row_counts"],
                        "restored_assets": restored_assets,
                    },
                )
            finally:
                fresh.close()

            return {
                "restored": True,
                "rolled_back": False,
                "backup_uid": uid,
                "pre_restore_backup_uid": pre_uid,
                "restored_assets": restored_assets,
                "row_counts": post_info["row_counts"],
            }
        except Exception as restore_err:
            # Step 13: Automatic rollback on failure!
            _atomic_sqlite_replace(rb_db_path, live_db_path)
            fresh = SessionLocal()
            try:
                record_backup_audit(
                    fresh,
                    action="production_restore_rolled_back",
                    actor=actor,
                    backup_uid=uid,
                    status="rolled_back",
                    detail={
                        "error": str(restore_err),
                        "pre_restore_backup_uid": pre_uid,
                        "pre_restore_local_path": pre_local_path,
                    },
                )
            finally:
                fresh.close()
            raise RuntimeError(f"Restoration failed and was automatically rolled back cleanly: {restore_err}")
        finally:
            set_maintenance_mode(False)
            shutil.rmtree(stage_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Persistent Job Queue, Crash Recovery, Scheduling & Backoff
# ---------------------------------------------------------------------------
def enqueue_backup_job(
    db: Session,
    *,
    direction: str,
    trigger: str = "scheduled",
    backup_record_id: Optional[int] = None,
    requested_by: Optional[int] = None,
    force: bool = False,
) -> Optional[BackupJob]:
    """Persistently enqueue a backup job with single-job-per-direction deduplication."""
    dedupe_key = f"{direction}:{backup_record_id or 'latest'}"
    existing = db.scalar(
        select(BackupJob).where(
            BackupJob.direction == direction,
            BackupJob.dedupe_key == dedupe_key,
            BackupJob.status.in_(["pending", "running", "retry_wait"]),
        )
    )
    if existing:
        if force and existing.status == "retry_wait":
            existing.status = "pending"
            existing.next_retry_at = None
            db.commit()
        return existing

    job = BackupJob(
        direction=direction,
        trigger=trigger,
        status="pending",
        dedupe_key=dedupe_key,
        backup_record_id=backup_record_id,
        requested_by=requested_by,
        created_at=datetime.utcnow(),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def recover_interrupted_backup_jobs(db: Session) -> int:
    """Recover `running` backup jobs interrupted by a backend crash/restart."""
    stuck = list(db.scalars(select(BackupJob).where(BackupJob.status == "running")).all())
    for j in stuck:
        j.status = "pending"
        j.next_retry_at = None
        j.error_message = "Recovered after backend restart"
    if stuck:
        db.commit()
    return len(stuck)


def process_single_backup_job(
    db: Session,
    job_id: int,
    *,
    force: bool = False,
    pb_client: Optional[PocketBaseClient] = None,
) -> Dict[str, Any]:
    job = db.get(BackupJob, job_id)
    if not job:
        return {"status": "missing"}
    if job.status not in ("pending", "retry_wait"):
        return {"status": job.status}

    now = datetime.utcnow()
    job.status = "running"
    job.started_at = now
    job.attempts = (job.attempts or 0) + 1
    db.commit()

    actor = db.get(User, job.requested_by) if job.requested_by else None
    try:
        if job.direction == "sqlite_to_pb":
            res = run_sqlite_to_pb_backup(
                db,
                trigger=job.trigger,
                force=force or (job.trigger in ("manual", "pre_restore")),
                actor=actor,
                pb_client=pb_client,
            )
            if res.get("record_id"):
                job.backup_record_id = res["record_id"]
        elif job.direction == "pb_to_local":
            res = run_pb_to_local_backup(
                db,
                trigger=job.trigger,
                force=force or (job.trigger == "manual"),
                actor=actor,
                pb_client=pb_client,
            )
            if res.get("record_id"):
                job.backup_record_id = res["record_id"]
        elif job.direction == "upload_staged":
            res = run_upload_staged_backups(db, backup_record_id=job.backup_record_id, pb_client=pb_client)
        elif job.direction == "retention_cleanup":
            res = run_retention_cleanup(db, actor=actor, pb_client=pb_client)
        else:
            raise ValueError(f"Unsupported backup job direction: {job.direction}")

        job.status = "skipped" if res.get("status") == "skipped" else "completed"
        job.result_summary_json = json.dumps(res, ensure_ascii=False)
        job.error_message = None
        job.finished_at = datetime.utcnow()
        db.commit()

        # After successful backup, opportunistically run retention cleanup
        if job.direction in ("sqlite_to_pb", "pb_to_local") and job.status == "completed":
            try:
                run_retention_cleanup(db, pb_client=pb_client)
            except Exception:
                pass
        return res
    except InsufficientDiskSpaceError as exc:
        job.status = "failed"
        job.error_message = str(exc)
        job.finished_at = datetime.utcnow()
        db.commit()
        return {"status": "failed", "error": str(exc)}
    except Exception as exc:
        err_msg = PocketBaseClient._redact_text(str(exc))
        job.error_message = err_msg
        if job.attempts < (job.max_attempts or 5):
            backoff_sec = min(3600, 30 * (2 ** max(0, job.attempts - 1)))
            job.status = "retry_wait"
            job.next_retry_at = datetime.utcnow() + timedelta(seconds=backoff_sec)
        else:
            job.status = "failed"
            job.finished_at = datetime.utcnow()
        db.commit()
        return {"status": job.status, "error": err_msg}


def maybe_enqueue_scheduled_backups(db: Session, *, now: Optional[datetime] = None) -> List[int]:
    """Check schedule intervals + staged uploads and enqueue due backup jobs (DB-backed, restart-safe)."""
    cfg = get_backup_config(db)
    if not cfg.get("auto_backup_enabled"):
        return []

    ref_now = now or datetime.utcnow()
    queued: List[int] = []

    # 1. SQLite -> PocketBase schedule (default 15m)
    if cfg.get("sqlite_to_pb_enabled", True):
        last_raw = _get_sys_val(db, BACKUP_LAST_SQLITE_AT_KEY)
        due = True
        if last_raw:
            try:
                last_dt = datetime.fromisoformat(last_raw)
                due = (ref_now - last_dt) >= timedelta(minutes=int(cfg["sqlite_interval_minutes"]))
            except Exception:
                due = True
        if due:
            j = enqueue_backup_job(db, direction="sqlite_to_pb", trigger="scheduled")
            if j:
                queued.append(j.id)

        # Also retry any locally staged backups waiting for PocketBase recovery
        has_staged = db.scalar(
            select(BackupRecord.id).where(
                BackupRecord.direction == "sqlite_to_pb",
                BackupRecord.status == "staged_local",
                BackupRecord.deleted_at.is_(None),
            ).limit(1)
        )
        if has_staged:
            j_up = enqueue_backup_job(db, direction="upload_staged", trigger="retry")
            if j_up:
                queued.append(j_up.id)

    # 2. PocketBase -> Local schedule (default 24h)
    if cfg.get("pb_to_local_enabled", True) and config.POCKETBASE_URL:
        last_pb_raw = _get_sys_val(db, BACKUP_LAST_PB_AT_KEY)
        due_pb = True
        if last_pb_raw:
            try:
                last_dt = datetime.fromisoformat(last_pb_raw)
                due_pb = (ref_now - last_dt) >= timedelta(hours=int(cfg["pb_interval_hours"]))
            except Exception:
                due_pb = True
        if due_pb:
            j_pb = enqueue_backup_job(db, direction="pb_to_local", trigger="scheduled")
            if j_pb:
                queued.append(j_pb.id)

    return queued


def compute_next_scheduled_times(db: Session) -> Dict[str, Optional[str]]:
    cfg = get_backup_config(db)
    if not cfg.get("auto_backup_enabled"):
        return {"next_sqlite_backup_at": None, "next_pb_backup_at": None}

    now = datetime.utcnow()
    out: Dict[str, Optional[str]] = {"next_sqlite_backup_at": None, "next_pb_backup_at": None}
    if cfg.get("sqlite_to_pb_enabled"):
        last_raw = _get_sys_val(db, BACKUP_LAST_SQLITE_AT_KEY)
        if last_raw:
            try:
                nxt = datetime.fromisoformat(last_raw) + timedelta(minutes=int(cfg["sqlite_interval_minutes"]))
                out["next_sqlite_backup_at"] = max(nxt, now).isoformat() + "Z"
            except Exception:
                out["next_sqlite_backup_at"] = now.isoformat() + "Z"
        else:
            out["next_sqlite_backup_at"] = now.isoformat() + "Z"
    if cfg.get("pb_to_local_enabled"):
        last_pb_raw = _get_sys_val(db, BACKUP_LAST_PB_AT_KEY)
        if last_pb_raw:
            try:
                nxt = datetime.fromisoformat(last_pb_raw) + timedelta(hours=int(cfg["pb_interval_hours"]))
                out["next_pb_backup_at"] = max(nxt, now).isoformat() + "Z"
            except Exception:
                out["next_pb_backup_at"] = now.isoformat() + "Z"
        else:
            out["next_pb_backup_at"] = now.isoformat() + "Z"
    return out
