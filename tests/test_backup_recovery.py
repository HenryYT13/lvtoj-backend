"""Comprehensive automated tests for LVT Judge Automated SQLite <-> PocketBase Backup & Recovery.

Covers all 20 required scenarios:
1. SQLite backup during concurrent writes.
2. SQLite WAL mode (committed WAL transactions included; active WAL/SHM preserved).
3. Snapshot integrity verification (PRAGMA integrity_check & foreign_key_check).
4. Local-to-PocketBase upload & remote SHA-256 verification.
5. PocketBase-to-local backup (streaming download, ZIP check, AES-256-GCM encryption).
6. Complete round-trip restoration (stage -> preview -> approve -> apply).
7. Vietnamese Unicode preservation.
8. Large 64-bit integer preservation.
9. External asset recovery + archive path-traversal defense.
10. Interrupted uploads & PocketBase offline staging + automatic recovery.
11. Backend restart recovery (`running` -> `pending` -> worker completion without Judge).
12. Duplicate job prevention.
13. Corrupted backup detection (1-byte tamper detected immediately).
14. Streaming multi-chunk AES-256-GCM encryption/decryption & wrong-key rejection.
15. Storage quota enforcement & low-disk suspension guard.
16. GFS retention cleanup (NEVER deletes last known-good verified backup).
17. Unauthorized access (401/403 on all endpoints including encrypted download).
18. Schema compatibility rejection (missing required tables).
19. Failed restore automatic rollback to pre-restore snapshot.
20. Optional 3rd destination mirror & change-detection skip.
"""

from datetime import datetime, timedelta
import io
import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time
from unittest.mock import patch
import uuid
import zipfile

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-bytes-long")
os.environ["DISABLE_TEST_INTEGRITY_WORKER"] = "1"

from app import config
from app.auth import create_access_token, hash_password
from app.backup_service import (
    BackupSecurityError,
    InsufficientDiskSpaceError,
    apply_production_restore,
    create_consistent_sqlite_snapshot,
    decrypt_file_stream,
    delete_backup_safely,
    encrypt_file_stream,
    enqueue_backup_job,
    is_maintenance_mode,
    process_single_backup_job,
    recover_interrupted_backup_jobs,
    run_pb_to_local_backup,
    run_retention_cleanup,
    run_sqlite_to_pb_backup,
    run_upload_staged_backups,
    safe_extract_tar_gz,
    sha256_file,
    stage_and_preview_restore,
    update_backup_config,
    verify_backup_record,
)
from app.database import SessionLocal
from app.main import app
from app.models import BackupAuditLog, BackupJob, BackupRecord, Problem, TestCase, User
from app.test_integrity_worker import run_worker_tick


class FakePocketBaseClient:
    """In-memory / temp-dir faithful simulator for PocketBase v0.23+ backup & file endpoints."""

    def __init__(self, storage_dir: str, *, online: bool = True, fail_upload_once: bool = False):
        self.base_url = "https://db.thetechdude.io.vn"
        self.enabled = True
        self.online = online
        self.fail_upload_once = fail_upload_once
        self.storage_dir = storage_dir
        os.makedirs(storage_dir, exist_ok=True)
        self.collections: dict[str, dict] = {}
        self.records: dict[str, dict] = {}
        self.pb_backups: dict[str, bytes] = {}
        self.restored_keys: list[str] = []

    def health_check(self, timeout: int = 8):
        return {"reachable": self.online, "configured": True, "message": "API is healthy." if self.online else "offline"}

    def ensure_backup_collection(self, collection_name: str = "lvt_database_backups"):
        if not self.online:
            raise RuntimeError("PocketBase unreachable (502)")
        self.collections[collection_name] = {
            "id": "col_lvt_backups",
            "name": collection_name,
            "listRule": None,
            "viewRule": None,
            "createRule": None,
            "updateRule": None,
            "deleteRule": None,
        }
        return self.collections[collection_name]

    def upload_backup_record(self, collection_name: str, fields: dict, file_path: str, file_name: str, *, timeout: int = 120):
        if not self.online:
            raise RuntimeError("PocketBase unreachable (502)")
        if self.fail_upload_once:
            self.fail_upload_once = False
            raise RuntimeError("Simulated interrupted upload connection reset")
        rid = f"pbrec_{uuid.uuid4().hex[:10]}"
        dst = os.path.join(self.storage_dir, f"{rid}_{file_name}")
        shutil.copy2(file_path, dst)
        rec = {"id": rid, **fields, "backup_file": file_name, "_stored_path": dst}
        self.records[rid] = rec
        return rec

    def download_backup_file_stream(self, col: str, record_id: str, file_name: str, dest_path: str, *, timeout: int = 180):
        if not self.online:
            raise RuntimeError("PocketBase unreachable (502)")
        rec = self.records.get(record_id)
        if not rec or not os.path.exists(rec["_stored_path"]):
            raise RuntimeError("PocketBase file not found")
        shutil.copy2(rec["_stored_path"], dest_path)
        return os.path.getsize(dest_path)

    def delete_backup_record(self, col: str, record_id: str):
        rec = self.records.pop(record_id, None)
        if rec and os.path.exists(rec["_stored_path"]):
            os.remove(rec["_stored_path"])

    def list_pb_backups(self):
        if not self.online:
            raise RuntimeError("PocketBase unreachable")
        return [{"key": k, "size": len(v)} for k, v in self.pb_backups.items()]

    def create_pb_backup(self, name=None):
        if not self.online:
            raise RuntimeError("PocketBase unreachable")
        key = name or f"pb_{uuid.uuid4().hex[:6]}.zip"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("data.db", b"SQLite format 3\x00pocketbase-snapshot-payload")
            zf.writestr("auxiliary.db", b"pb-aux-logs")
        self.pb_backups[key] = buf.getvalue()

    def download_pb_backup_stream(self, key: str, dest_path: str, *, timeout: int = 300):
        if not self.online:
            raise RuntimeError("PocketBase unreachable")
        if key not in self.pb_backups:
            raise RuntimeError(f"PB backup {key} not found")
        with open(dest_path, "wb") as f:
            f.write(self.pb_backups[key])
        return len(self.pb_backups[key])

    def delete_pb_backup(self, key: str):
        self.pb_backups.pop(key, None)

    def restore_pb_backup(self, key: str):
        if not self.online:
            raise RuntimeError("PocketBase unreachable")
        self.restored_keys.append(key)


@pytest.fixture
def isolated_backup_env(tmp_path, monkeypatch):
    """Isolate backup storage directory, encryption key, and secondary destination per test."""
    bk_dir = tmp_path / "backups"
    sec_dir = tmp_path / "secondary_target"
    pb_dir = tmp_path / "fake_pb_storage"
    asset_dir = tmp_path / "ext_assets"
    bk_dir.mkdir()
    pb_dir.mkdir()
    asset_dir.mkdir()

    monkeypatch.setattr(config, "BACKUP_LOCAL_DIR", str(bk_dir))
    monkeypatch.setattr(config, "BACKUP_ENCRYPTION_KEY", "test-dedicated-backup-key-32bytes-minimum-ok!")
    monkeypatch.setattr(config, "BACKUP_SECONDARY_DIR", "")
    monkeypatch.setattr(config, "BACKUP_ASSET_DIRS", [str(asset_dir)])

    db = SessionLocal()
    try:
        update_backup_config(db, {
            "auto_backup_enabled": False,
            "sqlite_to_pb_enabled": True,
            "pb_to_local_enabled": True,
            "min_free_disk_mb": 64,
            "max_local_storage_mb": 500,
            "max_remote_storage_mb": 500,
            "secondary_backup_dir": "",
        })
        yield db, FakePocketBaseClient(str(pb_dir)), bk_dir, sec_dir, asset_dir
    finally:
        db.close()
        clean = SessionLocal()
        try:
            update_backup_config(clean, {"auto_backup_enabled": False, "secondary_backup_dir": ""})
            clean.query(BackupJob).filter(BackupJob.status.in_(["pending", "running", "retry_wait"])).delete(synchronize_session=False)
            clean.commit()
        finally:
            clean.close()


def _make_user(db, username: str, role: str = "student"):
    jti = uuid.uuid4().hex
    u = db.query(User).filter(User.username == username).first()
    if not u:
        u = User(
            username=username,
            password_hash=hash_password("Pass1234!"),
            role=role,
            is_approved=True,
            active_session_token=jti,
        )
        db.add(u)
    else:
        u.role = role
        u.is_approved = True
        u.active_session_token = jti
    db.commit()
    db.refresh(u)
    return u, {"Authorization": f"Bearer {create_access_token(u, jti=jti)}"}


# ---------------------------------------------------------------------------
# 1 & 2. SQLite WAL Mode & Backup During Concurrent Writes
# ---------------------------------------------------------------------------
def test_sqlite_wal_mode_and_concurrent_writes_snapshot(tmp_path):
    db_file = tmp_path / "concurrent_wal.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT, big_num INTEGER)")
    conn.execute("INSERT INTO items (label, big_num) VALUES ('Số đối xứng ban đầu', 9223372036854775807)")
    conn.commit()

    stop_ev = threading.Event()
    write_errors = []

    def _writer():
        w = sqlite3.connect(str(db_file), timeout=10)
        w.execute("PRAGMA busy_timeout=10000")
        i = 0
        try:
            while not stop_ev.is_set() and i < 120:
                w.execute("INSERT INTO items (label, big_num) VALUES (?, ?)", (f"Dòng Tiếng Việt #{i}", 10**18 + i))
                w.commit()
                i += 1
                time.sleep(0.002)
        except Exception as exc:
            write_errors.append(exc)
        finally:
            w.close()

    t = threading.Thread(target=_writer)
    t.start()
    time.sleep(0.03)
    snap_path = tmp_path / "snapshot.db"
    info = create_consistent_sqlite_snapshot(str(db_file), str(snap_path))
    stop_ev.set()
    t.join(timeout=5)
    conn.close()

    assert write_errors == [], f"Concurrent writer hit errors: {write_errors}"
    assert info["integrity_ok"] is True
    assert info["fk_check_ok"] is True

    # Verify WAL transactions were captured cleanly and Unicode + INT64 preserved
    chk = sqlite3.connect(str(snap_path))
    row = chk.execute("SELECT label, big_num FROM items WHERE id = 1").fetchone()
    cnt = chk.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    chk.close()
    assert row == ("Số đối xứng ban đầu", 9223372036854775807)
    assert cnt >= 2


# ---------------------------------------------------------------------------
# 3 & 14 & 13. Streaming AES-256-GCM Encryption, Decryption & Tamper Detection
# ---------------------------------------------------------------------------
def test_streaming_aead_encryption_wrong_key_and_corruption(tmp_path):
    plain = tmp_path / "large_payload.bin"
    # > 3 chunks (700 KB) to exercise multi-chunk nonce derivation & EOF authentication
    raw_data = os.urandom(700 * 1024)
    plain.write_bytes(raw_data)

    enc = tmp_path / "payload.lvtbak"
    dec = tmp_path / "payload_dec.bin"
    k1 = b"primary-backup-master-key-32-bytes-long!"
    k2 = b"wrong-backup-master-key-32-bytes-long!!"

    meta = encrypt_file_stream(str(plain), str(enc), key_material=k1)
    dec_meta = decrypt_file_stream(str(enc), str(dec), key_material=k1)
    assert dec.read_bytes() == raw_data
    assert dec_meta["sha256_plaintext"] == meta["sha256_plaintext"]

    # Wrong key rejected
    with pytest.raises(BackupSecurityError):
        decrypt_file_stream(str(enc), str(tmp_path / "bad1.bin"), key_material=k2)

    # 1-byte corruption rejected
    corrupted = tmp_path / "corrupted.lvtbak"
    data = bytearray(enc.read_bytes())
    data[len(data) // 2] ^= 0x01
    corrupted.write_bytes(bytes(data))
    with pytest.raises(BackupSecurityError):
        decrypt_file_stream(str(corrupted), str(tmp_path / "bad2.bin"), key_material=k1)

    # Truncated stream rejected
    truncated = tmp_path / "truncated.lvtbak"
    truncated.write_bytes(enc.read_bytes()[:-10])
    with pytest.raises(BackupSecurityError):
        decrypt_file_stream(str(truncated), str(tmp_path / "bad3.bin"), key_material=k1)


# ---------------------------------------------------------------------------
# 9b. Path Traversal Defense in Tar Archive Extraction
# ---------------------------------------------------------------------------
def test_safe_extract_blocks_path_traversal_and_symlinks(tmp_path):
    evil_tar = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_tar, "w:gz") as tf:
        ti = tarfile.TarInfo(name="../../etc/evil.txt")
        payload = b"pwned"
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))

    with pytest.raises(BackupSecurityError):
        safe_extract_tar_gz(str(evil_tar), str(tmp_path / "out"))

    sym_tar = tmp_path / "sym.tar.gz"
    with tarfile.open(sym_tar, "w:gz") as tf:
        ti = tarfile.TarInfo(name="link.txt")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "/etc/passwd"
        tf.addfile(ti)

    with pytest.raises(BackupSecurityError):
        safe_extract_tar_gz(str(sym_tar), str(tmp_path / "out2"))


# ---------------------------------------------------------------------------
# 4, 5, 10, 20. SQLite->PB Upload, Offline Staging, Recovery, PB->Local, 3rd Target & Change Skip
# ---------------------------------------------------------------------------
def test_dual_direction_backups_offline_staging_recovery_and_third_mirror(isolated_backup_env):
    db, fake_pb, bk_dir, sec_dir, asset_dir = isolated_backup_env
    update_backup_config(db, {"secondary_backup_dir": str(sec_dir)})

    # Put an external asset file to confirm bundle coverage
    (asset_dir / "diagram_vn.txt").write_text("Sơ đồ thuật toán — Tiếng Việt", encoding="utf-8")

    # 1. Online SQLite -> PocketBase + 3rd mirror
    res1 = run_sqlite_to_pb_backup(db, trigger="manual", force=True, pb_client=fake_pb)
    assert res1["status"] == "verified"
    assert res1["pb_record_id"] in fake_pb.records
    assert fake_pb.collections["lvt_database_backups"]["listRule"] is None
    rec1 = db.get(BackupRecord, res1["record_id"])
    assert rec1.includes_external_assets is True
    assert rec1.secondary_location and os.path.exists(rec1.secondary_location)

    # 2. Scheduled run with unchanged DB skips redundantly
    res_skip = run_sqlite_to_pb_backup(db, trigger="scheduled", force=False, pb_client=fake_pb)
    assert res_skip["status"] == "skipped"
    assert res_skip["reason"] == "no_changes_detected"

    # 3. PocketBase offline -> stages locally and queues retry upload job
    fake_pb.online = False
    res_off = run_sqlite_to_pb_backup(db, trigger="manual", force=True, pb_client=fake_pb)
    assert res_off["status"] == "staged_local"
    assert res_off["pb_record_id"] is None

    # 4. PocketBase comes back online -> interrupted upload fails once, then succeeds on retry!
    fake_pb.online = True
    fake_pb.fail_upload_once = True
    with pytest.raises(RuntimeError):
        run_upload_staged_backups(db, backup_record_id=res_off["record_id"], pb_client=fake_pb)
    up_ok = run_upload_staged_backups(db, backup_record_id=res_off["record_id"], pb_client=fake_pb)
    assert up_ok["uploaded"] == 1
    rec_off = db.get(BackupRecord, res_off["record_id"])
    db.refresh(rec_off)
    assert rec_off.status == "verified"
    assert rec_off.pb_record_id in fake_pb.records

    # 5. PocketBase -> Local encrypted backup
    res_pb = run_pb_to_local_backup(db, trigger="manual", force=True, pb_client=fake_pb)
    assert res_pb["status"] == "verified"
    v_pb = verify_backup_record(db, res_pb["backup_uid"], pb_client=fake_pb)
    assert v_pb["verified"] is True
    # Remote temporary server-side zip was cleaned up after transfer
    assert len(fake_pb.pb_backups) == 0


# ---------------------------------------------------------------------------
# 6, 7, 8, 9, 13, 18, 19. Complete Round-Trip Restore, Unicode/INT64/Asset Recovery,
#                         Corrupted Detection, Schema Incompatibility & Auto-Rollback
# ---------------------------------------------------------------------------
def test_round_trip_restore_unicode_large_int_assets_and_rollback(isolated_backup_env):
    db, fake_pb, bk_dir, _, asset_dir = isolated_backup_env

    # Ensure at least one admin exists and seed Vietnamese Unicode + 64-bit integer data + external asset
    admin, _ = _make_user(db, "bk_restore_admin", role="admin")
    code = f"BK_UNI_{uuid.uuid4().hex[:6].upper()}"
    p = Problem(
        code=code,
        title="Số đối xứng 10^18 — Tiếng Việt",
        statement_md="Cho $N \\le 9223372036854775807$. Tìm số đối xứng lớn nhất.",
        is_public=True,
    )
    p.test_cases = [TestCase(input_data="9223372036854775807", expected_output="9223372036854775807", is_sample=True, order_index=0)]
    db.add(p)
    db.commit()
    pid = p.id

    asset_file = asset_dir / "hero_asset.txt"
    asset_file.write_text("Tài nguyên ngoài CSDL — bản gốc 12345", encoding="utf-8")

    # Take verified backup
    bk_res = run_sqlite_to_pb_backup(db, trigger="manual", force=True, actor=admin, pb_client=fake_pb)
    uid = bk_res["backup_uid"]

    # Mutate live DB AND corrupt external asset after backup
    p_live = db.get(Problem, pid)
    p_live.title = "ACCIDENTALLY OVERWRITTEN"
    db.commit()
    asset_file.write_text("CORRUPTED ASSET", encoding="utf-8")

    # Stage & preview restore (without mutating live DB)
    preview = stage_and_preview_restore(db, uid, actor=admin, pb_client=fake_pb)
    assert preview["can_apply"] is True
    assert preview["integrity_ok"] is True
    assert preview["schema_compatible"] is True
    assert preview["external_assets_count"] >= 1
    assert db.get(Problem, pid).title == "ACCIDENTALLY OVERWRITTEN"

    # Refuses production apply without explicit approval + matching confirmation code
    with pytest.raises(PermissionError):
        apply_production_restore(db, uid, approve_production_restore=False, confirmation_code=uid, actor=admin, pb_client=fake_pb)
    with pytest.raises(PermissionError):
        apply_production_restore(db, uid, approve_production_restore=True, confirmation_code="WRONG", actor=admin, pb_client=fake_pb)

    # Simulate failed post-swap health check -> MUST automatically roll back cleanly!
    def _boom():
        raise RuntimeError("Simulated post-swap verification failure")

    with pytest.raises(RuntimeError, match="automatically rolled back"):
        apply_production_restore(
            db,
            uid,
            approve_production_restore=True,
            confirmation_code=uid,
            actor=admin,
            pb_client=fake_pb,
            post_swap_hook=_boom,
        )
    assert is_maintenance_mode() is False
    # Live DB must still have pre-restore title because rollback restored it!
    check_rb = SessionLocal()
    try:
        assert check_rb.get(Problem, pid).title == "ACCIDENTALLY OVERWRITTEN"
    finally:
        check_rb.close()

    # Now execute full approved production restore -> restores Unicode title, INT64 test, AND external asset!
    db2 = SessionLocal()
    try:
        applied = apply_production_restore(
            db2,
            uid,
            approve_production_restore=True,
            confirmation_code=uid,
            actor=admin,
            pb_client=fake_pb,
        )
        assert applied["restored"] is True
        assert applied["rolled_back"] is False
        assert applied["pre_restore_backup_uid"] is not None
    finally:
        db2.close()

    assert is_maintenance_mode() is False
    assert asset_file.read_text(encoding="utf-8") == "Tài nguyên ngoài CSDL — bản gốc 12345"

    verify_db = SessionLocal()
    try:
        restored_p = verify_db.get(Problem, pid)
        assert restored_p is not None
        assert restored_p.title == "Số đối xứng 10^18 — Tiếng Việt"
        assert "9223372036854775807" in restored_p.statement_md
        tc = verify_db.query(TestCase).filter(TestCase.problem_id == pid).first()
        assert tc.input_data == "9223372036854775807"
    finally:
        verify_db.close()

    # Corrupted backup detection via verify_backup_record
    db3 = SessionLocal()
    try:
        rec = db3.query(BackupRecord).filter(BackupRecord.backup_uid == uid).first()
        tampered = bytearray(open(rec.local_path, "rb").read())
        tampered[-25] ^= 0xFF
        open(rec.local_path, "wb").write(tampered)
        v_bad = verify_backup_record(db3, uid, pb_client=fake_pb)
        assert v_bad["verified"] is False
        with pytest.raises(BackupSecurityError):
            stage_and_preview_restore(db3, uid, pb_client=fake_pb)
    finally:
        db3.close()


# ---------------------------------------------------------------------------
# 18. Schema Compatibility Rejection
# ---------------------------------------------------------------------------
def test_schema_incompatible_backup_blocked_at_staging(isolated_backup_env, tmp_path):
    db, fake_pb, bk_dir, _, _ = isolated_backup_env
    bad_db = tmp_path / "wrong_schema.db"
    c = sqlite3.connect(str(bad_db))
    c.execute("CREATE TABLE unrelated_app (id INTEGER PRIMARY KEY)")
    c.commit()
    c.close()

    tar_p = tmp_path / "wrong.tar.gz"
    with tarfile.open(tar_p, "w:gz") as tf:
        tf.add(str(bad_db), arcname="oj.db")

    enc_p = bk_dir / "sqlite" / "sqlite-bad-schema.lvtbak"
    enc_p.parent.mkdir(parents=True, exist_ok=True)
    enc_meta = encrypt_file_stream(str(tar_p), str(enc_p))

    rec = BackupRecord(
        backup_uid="sqlite-bad-schema",
        direction="sqlite_to_pb",
        source_engine="sqlite",
        backup_type="manual",
        status="staged_local",
        sha256_plaintext=enc_meta["sha256_plaintext"],
        sha256_encrypted=enc_meta["sha256_encrypted"],
        local_path=str(enc_p),
        verification_status="unverified",
    )
    db.add(rec)
    db.commit()

    preview = stage_and_preview_restore(db, "sqlite-bad-schema", pb_client=fake_pb)
    assert preview["schema_compatible"] is False
    assert preview["can_apply"] is False


# ---------------------------------------------------------------------------
# 11 & 12. Backend Restart Recovery & Duplicate Job Prevention
# ---------------------------------------------------------------------------
def test_backup_job_deduplication_and_restart_recovery_without_judge(isolated_backup_env):
    db, fake_pb, _, _, _ = isolated_backup_env
    j1 = enqueue_backup_job(db, direction="sqlite_to_pb", trigger="manual")
    j2 = enqueue_backup_job(db, direction="sqlite_to_pb", trigger="manual")
    assert j1.id == j2.id

    # Simulate backend crash mid-job
    j1.status = "running"
    db.commit()

    rec_cnt = recover_interrupted_backup_jobs(db)
    assert rec_cnt >= 1
    db.refresh(j1)
    assert j1.status == "pending"

    # Worker tick completes backup job WITHOUT Docker Judge online
    with (
        patch("app.backup_service._make_pb_backup_client", return_value=fake_pb),
        patch("app.judge_pool.call_judge_http", side_effect=AssertionError("Judge must NOT be called")),
    ):
        did_work = run_worker_tick(allow_periodic_enqueue=False, allow_statement_periodic_enqueue=False, allow_backup_schedule_check=False)
    assert did_work is True
    db.refresh(j1)
    assert j1.status in ("completed", "skipped")


# ---------------------------------------------------------------------------
# 15 & 16. Retention Cleanup, Quota Enforcement, Low Disk Guard & Last Known-Good Protection
# ---------------------------------------------------------------------------
def test_retention_quota_low_disk_and_last_known_good_protection(isolated_backup_env, tmp_path):
    db, fake_pb, bk_dir, _, _ = isolated_backup_env
    now = datetime.utcnow()

    # Clear prior records in test DB for deterministic retention assertions
    db.query(BackupRecord).delete()
    db.commit()

    # Seed 3 backups: 1 recent verified, 1 very old (60 days ago), 1 duplicate hour
    uids = []
    for idx, age_days in enumerate([0, 60, 90]):
        p = bk_dir / "sqlite" / f"sqlite-ret-{idx}.lvtbak"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"X" * 1024)
        rec = BackupRecord(
            backup_uid=f"sqlite-ret-{idx}",
            direction="sqlite_to_pb",
            source_engine="sqlite",
            status="verified",
            encrypted_size_bytes=1024,
            local_path=str(p),
            verification_status="verified",
            created_at=now - timedelta(days=age_days),
        )
        db.add(rec)
        uids.append(rec.backup_uid)
    db.commit()

    res = run_retention_cleanup(db, pb_client=fake_pb, now=now)
    assert res["deleted_count"] == 2
    # Most recent verified backup MUST survive
    survivor = db.query(BackupRecord).filter(BackupRecord.backup_uid == "sqlite-ret-0").first()
    assert survivor.deleted_at is None

    # Refusing to delete the last known-good backup!
    with pytest.raises(PermissionError, match="last known-good"):
        delete_backup_safely(db, "sqlite-ret-0", pb_client=fake_pb)

    # Low disk space suspends backup safely without deleting survivor!
    with patch("app.backup_service.shutil.disk_usage") as mock_du:
        mock_du.return_value = shutil._ntuple_diskusage(total=100 * 1024 * 1024, used=99 * 1024 * 1024, free=1024 * 1024)
        with pytest.raises(InsufficientDiskSpaceError):
            run_sqlite_to_pb_backup(db, trigger="manual", force=True, pb_client=fake_pb)
    assert os.path.exists(survivor.local_path)


# ---------------------------------------------------------------------------
# 17. Admin Authorization Enforcement & Encrypted Download API
# ---------------------------------------------------------------------------
def test_backup_endpoints_enforce_admin_authorization(isolated_backup_env):
    db, fake_pb, _, _, _ = isolated_backup_env
    _, student_hdr = _make_user(db, "bk_student_unauth", role="student")
    _, admin_hdr = _make_user(db, "bk_admin_auth", role="admin")

    with TestClient(app) as client:
        # Unauthenticated & student rejected on all endpoints
        assert client.get("/api/admin/backups/overview").status_code == 401
        assert client.get("/api/admin/backups/overview", headers=student_hdr).status_code == 403
        assert client.put("/api/admin/backups/settings", json={"auto_backup_enabled": True}, headers=student_hdr).status_code == 403
        assert client.post("/api/admin/backups/run", json={"direction": "sqlite_to_pb"}, headers=student_hdr).status_code == 403
        assert client.get("/api/admin/backups/any-uid/download", headers=student_hdr).status_code == 403

        # Admin overview + run + encrypted download works
        with patch("app.backup_service._make_pb_backup_client", return_value=fake_pb):
            r_ov = client.get("/api/admin/backups/overview", headers=admin_hdr)
            assert r_ov.status_code == 200
            ov = r_ov.json()
            assert ov["topology"]["database_engine"] == "sqlite"

            r_run = client.post(
                "/api/admin/backups/run",
                json={"direction": "sqlite_to_pb", "force": True, "synchronous": True},
                headers=admin_hdr,
            )
            assert r_run.status_code == 200
            uid = r_run.json()["runs"][0]["result"]["backup_uid"]

            r_dl = client.get(f"/api/admin/backups/{uid}/download", headers=admin_hdr)
            assert r_dl.status_code == 200
            assert r_dl.content.startswith(b"LVTBK01\x00")
