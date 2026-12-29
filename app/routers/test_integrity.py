"""Admin-only Test Case Integrity, Automated Validation, Repair, Rollback & Rejudge API."""

from datetime import datetime
import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth import require_admin
from ..database import get_db
from ..models import (
    Problem,
    StatementIntegrityFinding,
    StatementRepairRevision,
    StatementValidationJob,
    Submission,
    SubmissionRejudgeLog,
    TestCase,
    TestGenerationJob,
    TestIntegrityFinding,
    TestRepairRevision,
    TestValidationJob,
    User,
)
from ..schemas import (
    ApplyRepairsRequest,
    ApplyStatementRepairsRequest,
    AutoStatementValidationUpdate,
    AutoValidationSettingUpdate,
    CreateTestGenJobRequest,
    ProblemIntegrityConfigUpdate,
    PublishTestGenJobRequest,
    RollbackRepairRequest,
    RollbackStatementRepairRequest,
    StatementCheckRequest,
    ValidateProblemRequest,
    ValidateStatementRequest,
)
from ..testgen_service import (
    audit_incomplete_problems,
    create_or_get_testgen_job,
    process_testgen_job,
    publish_testgen_job,
    queue_incomplete_problems_for_completion,
    resume_testgen_job,
    serialize_testgen_job,
)
from ..statement_integrity_service import (
    RENDERER_CONFIG_VERSION,
    analyze_statement_content,
    apply_statement_repairs,
    build_unified_diff,
    bulk_apply_safe_statement_repairs,
    dismiss_statement_finding,
    enqueue_statement_validation_job,
    get_auto_statement_validation_record,
    get_statement_last_audit,
    is_auto_statement_validation_enabled,
    process_single_statement_job,
    queue_unverified_statements_incremental,
    rollback_statement_repair,
    set_auto_statement_validation_enabled,
)
from ..test_integrity_service import (
    JudgeOfflineError,
    apply_verified_repairs,
    compute_problem_integrity_hash,
    count_affected_submissions,
    enqueue_validation_job,
    get_affected_contests,
    get_auto_test_validation_record,
    get_last_successful_audit,
    is_auto_test_validation_enabled,
    maybe_enqueue_on_mutation,
    process_single_validation_job,
    queue_targeted_rejudge_for_problem,
    queue_unverified_problems_incremental,
    rollback_repair_revision,
    set_auto_test_validation_enabled,
)

router = APIRouter(prefix="/api/admin/test-integrity", tags=["test-integrity"])


def _safe_json(raw: Optional[str], default: Any = None) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _serialize_finding(f: TestIntegrityFinding, problem_map: Optional[Dict[int, Problem]] = None) -> Dict[str, Any]:
    p = problem_map.get(f.problem_id) if problem_map else f.problem
    return {
        "id": f.id,
        "job_id": f.job_id,
        "problem_id": f.problem_id,
        "problem_code": p.code if p else "",
        "problem_title": p.title if p else "",
        "test_case_id": f.test_case_id,
        "test_order_index": f.test_order_index,
        "status": f.status,
        "issue_type": f.issue_type,
        "original_input_preview": f.original_input_preview,
        "original_expected_output": f.original_expected_output,
        "proposed_expected_output": f.proposed_expected_output,
        "confidence": f.confidence,
        "evidence": _safe_json(f.evidence_json, {}),
        "repair_state": f.repair_state,
        "created_at": f.created_at.isoformat() if f.created_at else None,
        "updated_at": f.updated_at.isoformat() if f.updated_at else None,
    }


def _serialize_job(j: TestValidationJob, problem_map: Optional[Dict[int, Problem]] = None) -> Dict[str, Any]:
    p = problem_map.get(j.problem_id) if problem_map else j.problem
    return {
        "id": j.id,
        "problem_id": j.problem_id,
        "problem_code": p.code if p else "",
        "trigger": j.trigger,
        "status": j.status,
        "version_hash": j.version_hash,
        "auto_repair": bool(j.auto_repair),
        "attempts": j.attempts,
        "max_attempts": j.max_attempts,
        "next_retry_at": j.next_retry_at.isoformat() if j.next_retry_at else None,
        "summary": _safe_json(j.summary_json, None),
        "error_message": j.error_message,
        "started_at": j.started_at.isoformat() if j.started_at else None,
        "finished_at": j.finished_at.isoformat() if j.finished_at else None,
        "created_at": j.created_at.isoformat() if j.created_at else None,
    }


def _serialize_revision(r: TestRepairRevision, db: Session) -> Dict[str, Any]:
    applied_by_name = None
    if r.applied_by:
        u = db.get(User, r.applied_by)
        applied_by_name = u.username if u else None
    rolled_by_name = None
    if r.rolled_back_by:
        u = db.get(User, r.rolled_back_by)
        rolled_by_name = u.username if u else None
    return {
        "id": r.id,
        "problem_id": r.problem_id,
        "test_case_id": r.test_case_id,
        "finding_id": r.finding_id,
        "action": r.action,
        "original_expected_output": r.original_expected_output,
        "new_expected_output": r.new_expected_output,
        "applied_by": applied_by_name,
        "applied_automatically": bool(r.applied_automatically),
        "evidence": _safe_json(r.evidence_json, {}),
        "rolled_back_at": r.rolled_back_at.isoformat() if r.rolled_back_at else None,
        "rolled_back_by": rolled_by_name,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


@router.get("/settings")
def get_auto_validation_settings(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    rec = get_auto_test_validation_record(db)
    updated_by_username = None
    if rec and rec.updated_by:
        u = db.get(User, rec.updated_by)
        updated_by_username = u.username if u else None
    return {
        "auto_test_validation": is_auto_test_validation_enabled(db),
        "updated_at": rec.updated_at.isoformat() if rec and rec.updated_at else None,
        "updated_by": updated_by_username,
        "last_successful_audit": get_last_successful_audit(db),
    }


@router.put("/settings")
def update_auto_validation_settings(
    body: AutoValidationSettingUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    rec = set_auto_test_validation_enabled(db, body.auto_test_validation, updated_by=admin.id)
    queued_now = 0
    if body.auto_test_validation:
        queued_now = queue_unverified_problems_incremental(db, limit=10, trigger="auto_queue")
    return {
        "auto_test_validation": body.auto_test_validation,
        "queued_unverified_problems": queued_now,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
        "updated_by": admin.username,
        "last_successful_audit": get_last_successful_audit(db),
    }


@router.get("/overview")
def get_test_integrity_overview(
    status_filter: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Comprehensive admin dashboard overview of test integrity across all problems."""
    problems = list(db.scalars(select(Problem).order_by(Problem.id.asc())).all())
    problem_map = {p.id: p for p in problems}

    # Aggregate test counts per problem
    tc_rows = db.execute(
        select(
            TestCase.problem_id,
            TestCase.integrity_status,
            TestCase.is_quarantined,
            func.count(TestCase.id),
        ).group_by(TestCase.problem_id, TestCase.integrity_status, TestCase.is_quarantined)
    ).all()

    prob_tc_stats: Dict[int, Dict[str, int]] = {}
    total_tests = 0
    verified_tests = 0
    invalid_tests = 0
    unverified_tests = 0
    quarantined_tests = 0

    for pid, st, quar, cnt in tc_rows:
        c = int(cnt or 0)
        total_tests += c
        st_norm = (st or "UNVERIFIED").upper()
        slot = prob_tc_stats.setdefault(pid, {"total": 0, "VERIFIED": 0, "INVALID": 0, "UNVERIFIED": 0, "quarantined": 0})
        slot["total"] += c
        if quar:
            slot["quarantined"] += c
            quarantined_tests += c
        if st_norm == "VERIFIED":
            slot["VERIFIED"] += c
            verified_tests += c
        elif st_norm == "INVALID":
            slot["INVALID"] += c
            invalid_tests += c
        else:
            slot["UNVERIFIED"] += c
            unverified_tests += c

    prob_counts = {"VERIFIED": 0, "INVALID": 0, "UNVERIFIED": 0}
    for p in problems:
        st = (getattr(p, "integrity_status", None) or "UNVERIFIED").upper()
        prob_counts[st if st in prob_counts else "UNVERIFIED"] += 1

    pending_jobs_count = int(
        db.scalar(
            select(func.count(TestValidationJob.id)).where(
                TestValidationJob.status.in_(["pending", "running", "retry_wait"])
            )
        )
        or 0
    )

    # Discrepancies (latest active or recently applied/staged findings with issues)
    findings = list(
        db.scalars(
            select(TestIntegrityFinding)
            .where(TestIntegrityFinding.issue_type != "ok")
            .order_by(TestIntegrityFinding.updated_at.desc(), TestIntegrityFinding.id.desc())
            .limit(200)
        ).all()
    )

    open_discrepancies_by_prob: Dict[int, int] = {}
    proposed_repairs_by_prob: Dict[int, int] = {}
    for f in findings:
        if f.repair_state in ("none", "proposed", "staged_contest", "quarantined"):
            open_discrepancies_by_prob[f.problem_id] = open_discrepancies_by_prob.get(f.problem_id, 0) + 1
        if f.repair_state in ("proposed", "staged_contest") and f.proposed_expected_output is not None:
            proposed_repairs_by_prob[f.problem_id] = proposed_repairs_by_prob.get(f.problem_id, 0) + 1

    # Submission counts per problem
    sub_counts = dict(
        db.execute(select(Submission.problem_id, func.count(Submission.id)).group_by(Submission.problem_id)).all()
    )

    recent_jobs = list(
        db.scalars(select(TestValidationJob).order_by(TestValidationJob.created_at.desc()).limit(30)).all()
    )

    problem_rows = []
    for p in problems:
        st = (getattr(p, "integrity_status", None) or "UNVERIFIED").upper()
        if status_filter and status_filter.upper() != "ALL" and st != status_filter.upper():
            continue
        ts = prob_tc_stats.get(p.id, {"total": 0, "VERIFIED": 0, "INVALID": 0, "UNVERIFIED": 0, "quarantined": 0})
        contests = get_affected_contests(db, p.id)
        problem_rows.append({
            "id": p.id,
            "code": p.code,
            "title": p.title,
            "integrity_status": st,
            "total_tests": ts["total"],
            "verified_tests": ts["VERIFIED"],
            "invalid_tests": ts["INVALID"],
            "unverified_tests": ts["UNVERIFIED"],
            "quarantined_tests": ts["quarantined"],
            "open_discrepancies": open_discrepancies_by_prob.get(p.id, 0),
            "proposed_repairs": proposed_repairs_by_prob.get(p.id, 0),
            "has_reference": bool(getattr(p, "reference_solution_code", None)),
            "has_brute": bool(getattr(p, "brute_solution_code", None)),
            "has_validator": bool(getattr(p, "validator_code", None)),
            "checker_type": getattr(p, "checker_type", "exact") or "exact",
            "affected_submissions": int(sub_counts.get(p.id, 0)),
            "affected_contests": contests,
            "last_validated_at": p.last_validated_at.isoformat() if getattr(p, "last_validated_at", None) else None,
        })

    return {
        "auto_test_validation": is_auto_test_validation_enabled(db),
        "last_successful_audit": get_last_successful_audit(db),
        "totals": {
            "total_problems": len(problems),
            "verified_problems": prob_counts["VERIFIED"],
            "invalid_problems": prob_counts["INVALID"],
            "unverified_problems": prob_counts["UNVERIFIED"],
            "total_tests": total_tests,
            "verified_tests": verified_tests,
            "invalid_tests": invalid_tests,
            "unverified_tests": unverified_tests,
            "quarantined_tests": quarantined_tests,
            "pending_jobs": pending_jobs_count,
            "open_discrepancies": sum(open_discrepancies_by_prob.values()),
        },
        "problems": problem_rows,
        "discrepancies": [_serialize_finding(f, problem_map) for f in findings],
        "recent_jobs": [_serialize_job(j, problem_map) for j in recent_jobs],
    }


@router.get("/problems/{pid}")
def get_problem_integrity_detail(
    pid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    p = db.get(Problem, pid)
    if not p:
        raise HTTPException(404, "Problem not found")

    tcs = list(
        db.scalars(
            select(TestCase)
            .where(TestCase.problem_id == p.id)
            .order_by(TestCase.order_index.asc(), TestCase.id.asc())
        ).all()
    )
    findings = list(
        db.scalars(
            select(TestIntegrityFinding)
            .where(TestIntegrityFinding.problem_id == p.id)
            .order_by(TestIntegrityFinding.id.desc())
            .limit(200)
        ).all()
    )
    revisions = list(
        db.scalars(
            select(TestRepairRevision)
            .where(TestRepairRevision.problem_id == p.id)
            .order_by(TestRepairRevision.id.desc())
            .limit(100)
        ).all()
    )
    jobs = list(
        db.scalars(
            select(TestValidationJob)
            .where(TestValidationJob.problem_id == p.id)
            .order_by(TestValidationJob.id.desc())
            .limit(30)
        ).all()
    )
    rejudge_logs = list(
        db.scalars(
            select(SubmissionRejudgeLog)
            .where(SubmissionRejudgeLog.problem_id == p.id)
            .order_by(SubmissionRejudgeLog.id.desc())
            .limit(50)
        ).all()
    )

    return {
        "problem": {
            "id": p.id,
            "code": p.code,
            "title": p.title,
            "integrity_status": getattr(p, "integrity_status", "UNVERIFIED") or "UNVERIFIED",
            "integrity_hash": getattr(p, "integrity_hash", None),
            "current_hash": compute_problem_integrity_hash(p, tcs),
            "last_validated_at": p.last_validated_at.isoformat() if getattr(p, "last_validated_at", None) else None,
            "reference_solution_code": getattr(p, "reference_solution_code", None) or "",
            "reference_solution_lang": getattr(p, "reference_solution_lang", None) or "python3",
            "brute_solution_code": getattr(p, "brute_solution_code", None) or "",
            "brute_solution_lang": getattr(p, "brute_solution_lang", None) or "python3",
            "validator_code": getattr(p, "validator_code", None) or "",
            "constraints_json": getattr(p, "constraints_json", None) or "",
            "checker_type": getattr(p, "checker_type", None) or "exact",
            "checker_code": getattr(p, "checker_code", None) or "",
            "checker_tolerance": getattr(p, "checker_tolerance", None),
        },
        "affected_submissions": count_affected_submissions(db, p.id),
        "affected_contests": get_affected_contests(db, p.id),
        "tests": [
            {
                "id": tc.id,
                "order_index": tc.order_index,
                "is_sample": tc.is_sample,
                "subtask": tc.subtask,
                "integrity_status": getattr(tc, "integrity_status", "UNVERIFIED") or "UNVERIFIED",
                "is_quarantined": bool(getattr(tc, "is_quarantined", False)),
                "validation_detail": getattr(tc, "validation_detail", None),
                "last_validated_at": tc.last_validated_at.isoformat() if getattr(tc, "last_validated_at", None) else None,
            }
            for tc in tcs
        ],
        "findings": [_serialize_finding(f, {p.id: p}) for f in findings],
        "revisions": [_serialize_revision(r, db) for r in revisions],
        "jobs": [_serialize_job(j, {p.id: p}) for j in jobs],
        "rejudge_logs": [
            {
                "id": lg.id,
                "submission_id": lg.submission_id,
                "reason": lg.reason,
                "old_verdict": lg.old_verdict,
                "new_verdict": lg.new_verdict,
                "old_score": lg.old_score,
                "new_score": lg.new_score,
                "old_passed_tests": lg.old_passed_tests,
                "new_passed_tests": lg.new_passed_tests,
                "created_at": lg.created_at.isoformat() if lg.created_at else None,
            }
            for lg in rejudge_logs
        ],
    }


@router.put("/problems/{pid}/config")
def update_problem_integrity_config(
    pid: int,
    body: ProblemIntegrityConfigUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    p = db.get(Problem, pid)
    if not p:
        raise HTTPException(404, "Problem not found")

    data = body.model_dump(exclude_unset=True)
    for k, v in data.items():
        setattr(p, k, v)
    p.integrity_status = "UNVERIFIED"
    db.commit()
    db.refresh(p)

    job = maybe_enqueue_on_mutation(db, p.id, trigger="problem_changed", requested_by=admin.id)
    return {
        "ok": True,
        "problem_id": p.id,
        "queued_job_id": job.id if job else None,
    }


@router.post("/problems/{pid}/validate")
def trigger_problem_validation(
    pid: int,
    body: Optional[ValidateProblemRequest] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    req = body or ValidateProblemRequest()
    p = db.get(Problem, pid)
    if not p:
        raise HTTPException(404, "Problem not found")

    job = enqueue_validation_job(
        db,
        p.id,
        trigger="manual",
        auto_repair=req.auto_repair,
        requested_by=admin.id,
        force=req.force or True,
    )
    if not job:
        return {"status": "already_verified", "problem_id": p.id}

    if req.synchronous:
        result = process_single_validation_job(db, job.id)
        db.refresh(job)
        return {
            "status": job.status,
            "job": _serialize_job(job, {p.id: p}),
            "result": result,
        }

    return {"status": "queued", "job": _serialize_job(job, {p.id: p})}


@router.post("/validate-all")
def trigger_validate_all_problems(
    force: bool = Query(default=False),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    problems = list(db.scalars(select(Problem).order_by(Problem.id.asc())).all())
    queued_ids = []
    for p in problems:
        job = enqueue_validation_job(
            db,
            p.id,
            trigger="manual_audit_all",
            auto_repair=False,
            requested_by=admin.id,
            force=force,
        )
        if job:
            queued_ids.append(job.id)
    return {"status": "queued", "queued_jobs": len(queued_ids), "job_ids": queued_ids}


@router.get("/problems/{pid}/preview-repairs")
def preview_problem_repairs(
    pid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    p = db.get(Problem, pid)
    if not p:
        raise HTTPException(404, "Problem not found")

    findings = list(
        db.scalars(
            select(TestIntegrityFinding)
            .where(
                TestIntegrityFinding.problem_id == p.id,
                TestIntegrityFinding.repair_state.in_(["proposed", "staged_contest"]),
            )
            .order_by(TestIntegrityFinding.test_order_index.asc(), TestIntegrityFinding.id.asc())
        ).all()
    )
    contests = get_affected_contests(db, p.id)
    return {
        "problem_id": p.id,
        "problem_code": p.code,
        "problem_title": p.title,
        "requires_contest_approval": any(c["requires_approval"] for c in contests),
        "affected_contests": contests,
        "affected_submissions": count_affected_submissions(db, p.id),
        "proposed_repairs": [_serialize_finding(f, {p.id: p}) for f in findings],
    }


@router.post("/problems/{pid}/apply-repairs")
def apply_problem_repairs(
    pid: int,
    body: Optional[ApplyRepairsRequest] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    req = body or ApplyRepairsRequest()
    try:
        return apply_verified_repairs(
            db,
            pid,
            finding_ids=req.finding_ids,
            approve_contest_changes=req.approve_contest_changes,
            admin_id=admin.id,
            rejudge_affected=req.rejudge_affected,
        )
    except ValueError as e:
        raise HTTPException(404, str(e))
    except PermissionError as e:
        raise HTTPException(409, str(e))


@router.post("/problems/{pid}/rollback")
def rollback_problem_repair(
    pid: int,
    body: Optional[RollbackRepairRequest] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    req = body or RollbackRepairRequest()
    try:
        return rollback_repair_revision(
            db,
            pid,
            revision_id=req.revision_id,
            admin_id=admin.id,
            rejudge_affected=req.rejudge_affected,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/problems/{pid}/rejudge")
def rejudge_problem_affected_submissions(
    pid: int,
    synchronous: bool = Query(default=False),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    p = db.get(Problem, pid)
    if not p:
        raise HTTPException(404, "Problem not found")
    return queue_targeted_rejudge_for_problem(
        db,
        p.id,
        reason="admin_integrity_rejudge",
        rejudged_by=admin.id,
        synchronous=synchronous,
    )


# ==========================================
# PROBLEM STATEMENT MARKDOWN/LATEX INTEGRITY
# ==========================================
def _serialize_stmt_finding(f: StatementIntegrityFinding, p: Optional[Problem] = None) -> Dict[str, Any]:
    prob = p or f.problem
    diff = build_unified_diff(f.original_content, f.proposed_content, label=f.field) if f.proposed_content else []
    return {
        "id": f.id,
        "job_id": f.job_id,
        "problem_id": f.problem_id,
        "problem_code": prob.code if prob else "",
        "problem_title": prob.title if prob else "",
        "field": f.field,
        "status": f.status,
        "error_categories": _safe_json(f.error_categories_json, []),
        "issues": _safe_json(f.issues_json, []),
        "original_content": f.original_content,
        "proposed_content": f.proposed_content,
        "diff": diff,
        "source_content_hash": f.source_content_hash,
        "change_classification": f.change_classification,
        "repair_state": f.repair_state,
        "created_at": f.created_at.isoformat() if f.created_at else None,
        "updated_at": f.updated_at.isoformat() if f.updated_at else None,
    }


def _serialize_stmt_job(j: StatementValidationJob, problem_map: Optional[Dict[int, Problem]] = None) -> Dict[str, Any]:
    prob = problem_map.get(j.problem_id) if problem_map else j.problem
    return {
        "id": j.id,
        "problem_id": j.problem_id,
        "problem_code": prob.code if prob else "",
        "trigger": j.trigger,
        "status": j.status,
        "version_hash": j.version_hash,
        "auto_repair": bool(j.auto_repair),
        "attempts": j.attempts,
        "max_attempts": j.max_attempts,
        "summary": _safe_json(j.summary_json, None),
        "error_message": j.error_message,
        "created_at": j.created_at.isoformat() if j.created_at else None,
        "finished_at": j.finished_at.isoformat() if j.finished_at else None,
    }


@router.get("/statements/settings")
def get_statement_validation_settings(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    rec = get_auto_statement_validation_record(db)
    updated_by_username = None
    if rec and rec.updated_by:
        u = db.get(User, rec.updated_by)
        updated_by_username = u.username if u else None
    return {
        "auto_statement_validation": is_auto_statement_validation_enabled(db),
        "renderer_version": RENDERER_CONFIG_VERSION,
        "updated_at": rec.updated_at.isoformat() if rec and rec.updated_at else None,
        "updated_by": updated_by_username,
        "last_audit_at": get_statement_last_audit(db),
    }


@router.put("/statements/settings")
def update_statement_validation_settings(
    body: AutoStatementValidationUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    rec = set_auto_statement_validation_enabled(db, body.auto_statement_validation, updated_by=admin.id)
    queued_now = 0
    if body.auto_statement_validation:
        queued_now = queue_unverified_statements_incremental(db, limit=15, trigger="auto_queue")
    return {
        "auto_statement_validation": body.auto_statement_validation,
        "queued_problems": queued_now,
        "renderer_version": RENDERER_CONFIG_VERSION,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
        "updated_by": admin.username,
        "last_audit_at": get_statement_last_audit(db),
    }


@router.post("/statements/check")
def check_statement_live(
    body: StatementCheckRequest,
    _: User = Depends(require_admin),
):
    """Immediate stateless validation & safe repair preview for the Admin Problem Editor."""
    return analyze_statement_content(body.content, lang=body.lang)


@router.get("/statements/overview")
def get_statement_integrity_overview(
    status_filter: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Admin overview of Markdown & LaTeX formatting integrity across all problems."""
    # Lightweight metadata query (avoid loading all statement bodies simultaneously into RAM)
    rows = db.execute(
        select(
            Problem.id,
            Problem.code,
            Problem.title,
            Problem.statement_integrity_status,
            Problem.statement_last_validated_at,
        ).order_by(Problem.id.asc())
    ).all()

    status_counts = {"VERIFIED": 0, "REPAIRED": 0, "NEEDS_REVIEW": 0, "INVALID": 0, "UNVERIFIED": 0}
    prob_meta_map: Dict[int, Dict[str, Any]] = {}
    for pid, code, title, st, last_at in rows:
        s_norm = (st or "UNVERIFIED").upper()
        status_counts[s_norm if s_norm in status_counts else "UNVERIFIED"] += 1
        prob_meta_map[pid] = {
            "id": pid,
            "code": code,
            "title": title,
            "statement_integrity_status": s_norm,
            "statement_last_validated_at": last_at.isoformat() if last_at else None,
        }

    pending_jobs = int(
        db.scalar(
            select(func.count(StatementValidationJob.id)).where(
                StatementValidationJob.status.in_(["pending", "running", "retry_wait"])
            )
        )
        or 0
    )

    findings = list(
        db.scalars(
            select(StatementIntegrityFinding)
            .order_by(StatementIntegrityFinding.updated_at.desc(), StatementIntegrityFinding.id.desc())
            .limit(200)
        ).all()
    )

    cat_counts: Dict[str, int] = {}
    open_by_prob: Dict[int, int] = {}
    safe_proposed_by_prob: Dict[int, int] = {}
    for f in findings:
        cats = _safe_json(f.error_categories_json, [])
        if f.repair_state in ("none", "proposed", "staged_contest"):
            open_by_prob[f.problem_id] = open_by_prob.get(f.problem_id, 0) + 1
            for c in cats:
                cat_counts[c] = cat_counts.get(c, 0) + 1
        if f.repair_state in ("proposed", "staged_contest") and f.proposed_content:
            safe_proposed_by_prob[f.problem_id] = safe_proposed_by_prob.get(f.problem_id, 0) + 1

    problem_list = []
    for pid, meta in prob_meta_map.items():
        if status_filter and status_filter.upper() != "ALL" and meta["statement_integrity_status"] != status_filter.upper():
            continue
        contests = get_affected_contests(db, pid)
        problem_list.append({
            **meta,
            "open_findings": open_by_prob.get(pid, 0),
            "proposed_repairs": safe_proposed_by_prob.get(pid, 0),
            "affected_contests": contests,
        })

    recent_jobs = list(
        db.scalars(select(StatementValidationJob).order_by(StatementValidationJob.created_at.desc()).limit(30)).all()
    )
    prob_obj_map = {p.id: p for p in db.scalars(select(Problem).where(Problem.id.in_({f.problem_id for f in findings} | {j.problem_id for j in recent_jobs}))).all()} if (findings or recent_jobs) else {}

    return {
        "auto_statement_validation": is_auto_statement_validation_enabled(db),
        "renderer_version": RENDERER_CONFIG_VERSION,
        "last_audit_at": get_statement_last_audit(db),
        "totals": {
            "total_problems": len(rows),
            "verified": status_counts["VERIFIED"],
            "repaired": status_counts["REPAIRED"],
            "needs_review": status_counts["NEEDS_REVIEW"],
            "invalid": status_counts["INVALID"],
            "unverified": status_counts["UNVERIFIED"],
            "pending_jobs": pending_jobs,
            "safe_repairs_available": sum(safe_proposed_by_prob.values()),
        },
        "error_categories": cat_counts,
        "problems": problem_list,
        "findings": [_serialize_stmt_finding(f, prob_obj_map.get(f.problem_id)) for f in findings],
        "recent_jobs": [_serialize_stmt_job(j, prob_obj_map) for j in recent_jobs],
    }


@router.get("/statements/problems/{pid}")
def get_problem_statement_integrity_detail(
    pid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    p = db.get(Problem, pid)
    if not p:
        raise HTTPException(404, "Problem not found")

    findings = list(
        db.scalars(
            select(StatementIntegrityFinding)
            .where(StatementIntegrityFinding.problem_id == p.id)
            .order_by(StatementIntegrityFinding.id.desc())
            .limit(50)
        ).all()
    )
    revisions = list(
        db.scalars(
            select(StatementRepairRevision)
            .where(StatementRepairRevision.problem_id == p.id)
            .order_by(StatementRepairRevision.id.desc())
            .limit(50)
        ).all()
    )
    jobs = list(
        db.scalars(
            select(StatementValidationJob)
            .where(StatementValidationJob.problem_id == p.id)
            .order_by(StatementValidationJob.id.desc())
            .limit(20)
        ).all()
    )
    contests = get_affected_contests(db, p.id)
    return {
        "problem": {
            "id": p.id,
            "code": p.code,
            "title": p.title,
            "statement_integrity_status": getattr(p, "statement_integrity_status", "UNVERIFIED") or "UNVERIFIED",
            "statement_last_validated_at": p.statement_last_validated_at.isoformat() if getattr(p, "statement_last_validated_at", None) else None,
        },
        "requires_contest_approval": any(c["requires_approval"] for c in contests),
        "affected_contests": contests,
        "findings": [_serialize_stmt_finding(f, p) for f in findings],
        "revisions": [
            {
                "id": r.id,
                "field": r.field,
                "change_classification": r.change_classification,
                "applied_automatically": bool(r.applied_automatically),
                "rolled_back_at": r.rolled_back_at.isoformat() if r.rolled_back_at else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "diff": build_unified_diff(r.original_content, r.repaired_content, label=r.field),
            }
            for r in revisions
        ],
        "jobs": [_serialize_stmt_job(j, {p.id: p}) for j in jobs],
    }


@router.post("/statements/problems/{pid}/validate")
def trigger_statement_validation(
    pid: int,
    body: Optional[ValidateStatementRequest] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    req = body or ValidateStatementRequest()
    p = db.get(Problem, pid)
    if not p:
        raise HTTPException(404, "Problem not found")

    job = enqueue_statement_validation_job(
        db,
        p.id,
        trigger="manual",
        auto_repair=req.auto_repair,
        requested_by=admin.id,
        force=req.force or True,
    )
    if not job:
        return {"status": "already_verified", "problem_id": p.id}

    if req.synchronous:
        result = process_single_statement_job(db, job.id)
        db.refresh(job)
        return {"status": job.status, "job": _serialize_stmt_job(job, {p.id: p}), "result": result}
    return {"status": "queued", "job": _serialize_stmt_job(job, {p.id: p})}


@router.post("/statements/validate-all")
def trigger_validate_all_statements(
    force: bool = Query(default=False),
    synchronous: bool = Query(default=False),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    pids = list(db.scalars(select(Problem.id).order_by(Problem.id.asc())).all())
    queued_ids = []
    completed = 0
    for pid in pids:
        job = enqueue_statement_validation_job(
            db,
            pid,
            trigger="manual_audit_all",
            auto_repair=False,
            requested_by=admin.id,
            force=force,
        )
        if job:
            queued_ids.append(job.id)
            if synchronous:
                process_single_statement_job(db, job.id)
                completed += 1
    return {"status": "completed" if synchronous else "queued", "queued_jobs": len(queued_ids), "completed": completed}


@router.post("/statements/bulk-apply-safe")
def bulk_apply_safe_repairs_endpoint(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    return bulk_apply_safe_statement_repairs(db, admin_id=admin.id)


@router.post("/statements/problems/{pid}/apply")
def apply_problem_statement_repairs(
    pid: int,
    body: Optional[ApplyStatementRepairsRequest] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    req = body or ApplyStatementRepairsRequest()
    try:
        return apply_statement_repairs(
            db,
            pid,
            finding_ids=req.finding_ids,
            approve_contest_changes=req.approve_contest_changes,
            approve_semantic_changes=req.approve_semantic_changes,
            admin_id=admin.id,
        )
    except ValueError as e:
        raise HTTPException(404, str(e))
    except PermissionError as e:
        raise HTTPException(409, str(e))


@router.post("/statements/problems/{pid}/findings/{fid}/dismiss")
def dismiss_problem_statement_finding(
    pid: int,
    fid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    try:
        return dismiss_statement_finding(db, pid, fid)
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.post("/statements/problems/{pid}/rollback")
def rollback_problem_statement_repair(
    pid: int,
    body: Optional[RollbackStatementRepairRequest] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    req = body or RollbackStatementRepairRequest()
    try:
        return rollback_statement_repair(db, pid, revision_id=req.revision_id, admin_id=admin.id)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ===========================================================================
# Persistent Adaptive Test Generation Jobs (Exact 40-Test Default Enforcement)
# ===========================================================================

@router.post("/testgen/jobs")
def create_testgen_job_endpoint(
    body: CreateTestGenJobRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Create (or deduplicate) a persistent adaptive test generation job.

    When `synchronous=False` (default for live UI progress polling), the job is
    queued for the background integrity worker and returns immediately with `job_id`.
    """
    try:
        job = create_or_get_testgen_job(
            db,
            statement_md=body.statement_md,
            count=body.count,
            custom_prompt=body.custom_prompt,
            problem_id=body.problem_id,
            preserve_existing_tests=body.preserve_existing_tests,
            requested_by=admin.id,
        )
        if body.synchronous:
            return process_testgen_job(db, job.id, api_key=body.api_key or None)
        return serialize_testgen_job(job, include_tests=True)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/testgen/jobs")
def list_testgen_jobs_endpoint(
    problem_id: Optional[int] = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    q = select(TestGenerationJob).order_by(TestGenerationJob.created_at.desc(), TestGenerationJob.id.desc())
    if problem_id is not None:
        q = q.where(TestGenerationJob.problem_id == problem_id)
    jobs = list(db.scalars(q.limit(limit)).all())
    return {"jobs": [serialize_testgen_job(j, include_tests=False) for j in jobs]}


@router.get("/testgen/jobs/{job_id}")
def get_testgen_job_endpoint(
    job_id: int,
    include_tests: bool = Query(default=True),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    job = db.get(TestGenerationJob, job_id)
    if not job:
        raise HTTPException(404, f"TestGenerationJob #{job_id} not found")
    return serialize_testgen_job(job, include_tests=include_tests)


@router.post("/testgen/jobs/{job_id}/resume")
def resume_testgen_job_endpoint(
    job_id: int,
    synchronous: bool = Query(default=False),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    try:
        job = resume_testgen_job(db, job_id)
        if synchronous:
            return process_testgen_job(db, job.id)
        return serialize_testgen_job(job, include_tests=True)
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.post("/testgen/jobs/{job_id}/publish")
def publish_testgen_job_endpoint(
    job_id: int,
    body: Optional[PublishTestGenJobRequest] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    req = body or PublishTestGenJobRequest()
    try:
        return publish_testgen_job(
            db,
            job_id,
            problem_id=req.problem_id,
            admin_id=admin.id,
            approve_contest_changes=req.approve_contest_changes,
            rejudge_affected=req.rejudge_affected,
        )
    except PermissionError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/testgen/audit-incomplete")
def audit_incomplete_problems_endpoint(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    return audit_incomplete_problems(db)


@router.post("/testgen/queue-incomplete")
def queue_incomplete_problems_endpoint(
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    return queue_incomplete_problems_for_completion(db, requested_by=admin.id, limit=limit)
