"""Shared single-concurrency, contestant-priority background worker for Test Case & Statement Integrity.

Reuses one worker thread for both:
- TestValidationJob (requires active sandboxed judge; pauses/retries with backoff if judge offline)
- StatementValidationJob (pure local deterministic AST/LaTeX validation; works even when Docker/VPS Judge is offline)
"""

from datetime import datetime
import os
import threading
import time
from typing import Optional

from sqlalchemy import or_, select

from .database import SessionLocal
from .judge_pool import active_contestant_jobs, has_active_judge_configured
from .models import BackupJob, StatementValidationJob, TestGenerationJob, TestValidationJob
from .backup_service import (
    maybe_enqueue_scheduled_backups,
    process_single_backup_job,
    recover_interrupted_backup_jobs,
)
from .statement_integrity_service import (
    is_auto_statement_validation_enabled,
    process_single_statement_job,
    queue_unverified_statements_incremental,
    recover_interrupted_statement_jobs,
)
from .test_integrity_service import (
    is_auto_test_validation_enabled,
    process_single_validation_job,
    queue_unverified_problems_incremental,
    recover_interrupted_jobs,
)
from .testgen_service import (
    process_testgen_job,
    recover_interrupted_testgen_jobs,
)

_worker_lock = threading.Lock()
_worker_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()

POLL_INTERVAL_SEC = max(2.0, float(os.getenv("TEST_INTEGRITY_POLL_SEC", "5")))
PERIODIC_AUDIT_INTERVAL_SEC = max(60.0, float(os.getenv("TEST_INTEGRITY_AUDIT_INTERVAL_SEC", "900")))
STATEMENT_AUDIT_INTERVAL_SEC = max(60.0, float(os.getenv("STATEMENT_AUDIT_INTERVAL_SEC", "86400")))
PERIODIC_BATCH_SIZE = max(1, int(os.getenv("TEST_INTEGRITY_BATCH_SIZE", "5")))
STATEMENT_BATCH_SIZE = max(1, int(os.getenv("STATEMENT_INTEGRITY_BATCH_SIZE", "10")))
BACKUP_SCHEDULE_CHECK_INTERVAL_SEC = max(15.0, float(os.getenv("BACKUP_SCHEDULE_CHECK_SEC", "60")))


def _pick_next_due_backup_job_id() -> Optional[int]:
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        job = db.scalar(
            select(BackupJob)
            .where(
                or_(
                    BackupJob.status == "pending",
                    (
                        (BackupJob.status == "retry_wait")
                        & (
                            BackupJob.next_retry_at.is_(None)
                            | (BackupJob.next_retry_at <= now)
                        )
                    ),
                )
            )
            .order_by(BackupJob.created_at.asc(), BackupJob.id.asc())
            .limit(1)
        )
        return job.id if job else None
    finally:
        db.close()


def _pick_next_due_testgen_job_id() -> Optional[int]:
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        job = db.scalar(
            select(TestGenerationJob)
            .where(
                or_(
                    TestGenerationJob.status == "pending",
                    (
                        (TestGenerationJob.status == "retry_wait")
                        & (
                            TestGenerationJob.next_retry_at.is_(None)
                            | (TestGenerationJob.next_retry_at <= now)
                        )
                    ),
                )
            )
            .order_by(TestGenerationJob.created_at.asc(), TestGenerationJob.id.asc())
            .limit(1)
        )
        return job.id if job else None
    finally:
        db.close()


def _pick_next_due_test_job_id() -> Optional[int]:
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        job = db.scalar(
            select(TestValidationJob)
            .where(
                or_(
                    TestValidationJob.status == "pending",
                    (
                        (TestValidationJob.status == "retry_wait")
                        & (
                            TestValidationJob.next_retry_at.is_(None)
                            | (TestValidationJob.next_retry_at <= now)
                        )
                    ),
                )
            )
            .order_by(TestValidationJob.created_at.asc(), TestValidationJob.id.asc())
            .limit(1)
        )
        return job.id if job else None
    finally:
        db.close()


def _pick_next_due_statement_job_id() -> Optional[int]:
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        job = db.scalar(
            select(StatementValidationJob)
            .where(
                or_(
                    StatementValidationJob.status == "pending",
                    (
                        (StatementValidationJob.status == "retry_wait")
                        & (
                            StatementValidationJob.next_retry_at.is_(None)
                            | (StatementValidationJob.next_retry_at <= now)
                        )
                    ),
                )
            )
            .order_by(StatementValidationJob.created_at.asc(), StatementValidationJob.id.asc())
            .limit(1)
        )
        return job.id if job else None
    finally:
        db.close()


def run_worker_tick(
    *,
    allow_periodic_enqueue: bool = False,
    allow_statement_periodic_enqueue: bool = False,
    allow_backup_schedule_check: bool = False,
) -> bool:
    """Process at most one due background job (backup, statement, or test), yielding to live contestant traffic."""
    if active_contestant_jobs() > 0:
        return False

    if allow_periodic_enqueue or allow_statement_periodic_enqueue or allow_backup_schedule_check:
        db = SessionLocal()
        try:
            if allow_periodic_enqueue and is_auto_test_validation_enabled(db):
                queue_unverified_problems_incremental(db, limit=PERIODIC_BATCH_SIZE, trigger="periodic_audit")
            if allow_statement_periodic_enqueue and is_auto_statement_validation_enabled(db):
                queue_unverified_statements_incremental(db, limit=STATEMENT_BATCH_SIZE, trigger="periodic_audit")
            if allow_backup_schedule_check:
                maybe_enqueue_scheduled_backups(db)
        finally:
            db.close()

    # Backup jobs do not require Docker/VPS judge availability
    backup_job_id = _pick_next_due_backup_job_id()
    if backup_job_id is not None:
        db = SessionLocal()
        try:
            process_single_backup_job(db, backup_job_id)
            return True
        finally:
            db.close()

    # Statement validation is lightweight & does not require the Docker/VPS judge
    stmt_job_id = _pick_next_due_statement_job_id()
    if stmt_job_id is not None:
        db = SessionLocal()
        try:
            process_single_statement_job(db, stmt_job_id)
            return True
        finally:
            db.close()

    # Persistent adaptive test generation jobs (prioritize interactive admin generation before periodic audits)
    testgen_job_id = _pick_next_due_testgen_job_id()
    if testgen_job_id is not None:
        db = SessionLocal()
        try:
            process_testgen_job(db, testgen_job_id)
            return True
        finally:
            db.close()

    test_job_id = _pick_next_due_test_job_id()
    if test_job_id is None:
        return False

    db = SessionLocal()
    try:
        if not has_active_judge_configured(db):
            process_single_validation_job(db, test_job_id)
            return True
        process_single_validation_job(db, test_job_id)
        return True
    finally:
        db.close()


def _worker_loop() -> None:
    db = SessionLocal()
    try:
        rec_t = recover_interrupted_jobs(db)
        rec_s = recover_interrupted_statement_jobs(db)
        rec_b = recover_interrupted_backup_jobs(db)
        rec_g = recover_interrupted_testgen_jobs(db)
        if rec_t or rec_s or rec_b or rec_g:
            print(
                f"[integrity-worker] Recovered {rec_t} test, {rec_s} statement, "
                f"{rec_b} backup, {rec_g} testgen job(s) after restart."
            )
    except Exception as e:
        print(f"[integrity-worker] Startup recovery error: {e}")
    finally:
        db.close()

    last_test_periodic_ts = 0.0
    last_stmt_periodic_ts = 0.0
    last_backup_check_ts = 0.0
    while not _stop_event.is_set():
        try:
            now_mono = time.monotonic()
            do_test_periodic = (now_mono - last_test_periodic_ts) >= PERIODIC_AUDIT_INTERVAL_SEC
            do_stmt_periodic = (now_mono - last_stmt_periodic_ts) >= STATEMENT_AUDIT_INTERVAL_SEC
            do_backup_check = (now_mono - last_backup_check_ts) >= BACKUP_SCHEDULE_CHECK_INTERVAL_SEC
            if do_test_periodic:
                last_test_periodic_ts = now_mono
            if do_stmt_periodic:
                last_stmt_periodic_ts = now_mono
            if do_backup_check:
                last_backup_check_ts = now_mono
            did_work = run_worker_tick(
                allow_periodic_enqueue=do_test_periodic,
                allow_statement_periodic_enqueue=do_stmt_periodic,
                allow_backup_schedule_check=do_backup_check,
            )
            if not did_work:
                _stop_event.wait(POLL_INTERVAL_SEC)
            else:
                _stop_event.wait(0.25)
        except Exception as e:
            print(f"[integrity-worker] Worker loop error: {e}")
            _stop_event.wait(POLL_INTERVAL_SEC)


def start_integrity_worker() -> None:
    """Start the shared single background integrity worker unless disabled (e.g. during unit tests)."""
    global _worker_thread
    if os.getenv("DISABLE_TEST_INTEGRITY_WORKER", "").strip().lower() in ("1", "true", "yes"):
        return
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():
            return
        _stop_event.clear()
        _worker_thread = threading.Thread(
            target=_worker_loop,
            daemon=True,
            name="lvtoj-integrity-worker",
        )
        _worker_thread.start()


def stop_integrity_worker() -> None:
    _stop_event.set()
