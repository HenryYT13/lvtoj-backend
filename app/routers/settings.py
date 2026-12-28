"""Admin Judge Settings & public judging mode status endpoints."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..auth import require_admin
from ..database import get_db
from ..judge_pool import (
    get_active_judge_mode,
    get_vps_judging_mode_record,
    is_vps_judging_mode,
    probe_home_judges,
    probe_vps_judge,
    set_vps_judging_mode,
)
from ..models import User
from ..schemas import JudgeSettingsUpdate

router = APIRouter(tags=["settings"])


def _build_admin_judge_settings_payload(db: Session) -> dict:
    rec = get_vps_judging_mode_record(db)
    enabled = is_vps_judging_mode(db)
    vps_status = probe_vps_judge(timeout=3.0)
    home_statuses = probe_home_judges(timeout=2.5)
    updated_by_username = None
    if rec and rec.updated_by:
        editor = db.get(User, rec.updated_by)
        if editor:
            updated_by_username = editor.username

    return {
        "vps_judging_mode": enabled,
        "active_mode": "vps" if enabled else "home",
        "updated_at": rec.updated_at.isoformat() if rec and rec.updated_at else None,
        "updated_by": updated_by_username,
        "vps_judge": vps_status,
        "home_judges": home_statuses,
    }


@router.get("/api/admin/judge-settings")
def get_admin_judge_settings(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Return global judging mode settings and live availability of VPS and home judges."""
    return _build_admin_judge_settings_payload(db)


@router.put("/api/admin/judge-settings")
def update_admin_judge_settings(
    body: JudgeSettingsUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Toggle global VPS Judging Mode (admin-only). Does not interrupt running submissions."""
    set_vps_judging_mode(db, body.vps_judging_mode, updated_by=admin.id)
    return _build_admin_judge_settings_payload(db)


@router.get("/api/judge/mode")
def get_public_judge_mode(db: Session = Depends(get_db)):
    """Lightweight public status of active judging mode and VPS fallback availability."""
    enabled = is_vps_judging_mode(db)
    vps = probe_vps_judge(timeout=2.0)
    return {
        "active_mode": get_active_judge_mode(db),
        "vps_judging_mode": enabled,
        "vps_configured": vps["configured"],
        "vps_available": vps["available"],
        "vps_status": vps["status"],
        "active_jobs": vps["active_jobs"],
        "queued_jobs": vps["queued_jobs"],
        "max_concurrent_jobs": vps["max_concurrent_jobs"],
        "max_queue_size": vps["max_queue_size"],
    }
