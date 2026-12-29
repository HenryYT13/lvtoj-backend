"""Single-concurrency, contestant-priority background worker for Test Case Integrity."""

from datetime import datetime
import os
import threading
import time
from typing import Optional

from sqlalchemy import or_, select

from .database import SessionLocal
from .judge_pool import active_contestant_jobs, has_active_judge_configured
from .models import TestValidationJob
from .test_integrity_service import (
    is_auto_test_validation_enabled,
    process_single_validation_job,
    queue_unverified_problems_incremental,
    recover_interrupted_jobs,
)

_worker_lock = threading.Lock()
_worker_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()

POLL_INTERVAL_SEC = max(2.0, float(os.getenv("TEST_INTEGRITY_POLL_SEC", "5")))
PERIODIC_AUDIT_INTERVAL_SEC = max(60.0, float(os.getenv("TEST_INTEGRITY_AUDIT_INTERVAL_SEC", "900")))
PERIODIC_BATCH_SIZE = max(1, int(os.getenv("TEST_INTEGRITY_BATCH_SIZE", "5")))


def _pick_next_due_job_id() -> Optional[int]:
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


def run_worker_tick(*, allow_periodic_enqueue: bool = False) -> bool:
    """Process at most one due validation job (testable synchronously without threads)."""
    if active_contestant_jobs() > 0:
        return False

    db = SessionLocal()
    try:
        if allow_periodic_enqueue and is_auto_test_validation_enabled(db):
            queue_unverified_problems_incremental(db, limit=PERIODIC_BATCH_SIZE, trigger="periodic_audit")
    finally:
        db.close()

    job_id = _pick_next_due_job_id()
    if job_id is None:
        return False

    db = SessionLocal()
    try:
        if not has_active_judge_configured(db):
            # Still process so it records retry_wait with backoff cleanly
            process_single_validation_job(db, job_id)
            return True
        process_single_validation_job(db, job_id)
        return True
    finally:
        db.close()


def _worker_loop() -> None:
    # Recover any jobs interrupted by a prior backend restart
    db = SessionLocal()
    try:
        recovered = recover_interrupted_jobs(db)
        if recovered:
            print(f"[test-integrity] Recovered {recovered} interrupted validation job(s) after restart.")
    except Exception as e:
        print(f"[test-integrity] Startup recovery error: {e}")
    finally:
        db.close()

    last_periodic_ts = 0.0
    while not _stop_event.is_set():
        try:
            now_mono = time.monotonic()
            do_periodic = (now_mono - last_periodic_ts) >= PERIODIC_AUDIT_INTERVAL_SEC
            if do_periodic:
                last_periodic_ts = now_mono
            did_work = run_worker_tick(allow_periodic_enqueue=do_periodic)
            if not did_work:
                _stop_event.wait(POLL_INTERVAL_SEC)
            else:
                # Brief yield between jobs so HTTP API and contestant traffic stay responsive
                _stop_event.wait(0.5)
        except Exception as e:
            print(f"[test-integrity] Worker loop error: {e}")
            _stop_event.wait(POLL_INTERVAL_SEC)


def start_integrity_worker() -> None:
    """Start the single background test-integrity worker unless disabled (e.g. during unit tests)."""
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
            name="lvtoj-test-integrity-worker",
        )
        _worker_thread.start()


def stop_integrity_worker() -> None:
    _stop_event.set()
