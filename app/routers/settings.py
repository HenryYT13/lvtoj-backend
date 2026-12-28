"""Admin Judge Settings, AI Provider Settings, and public judging mode status endpoints."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..ai_provider import get_ai_diagnostics, set_ai_provider_priority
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
from ..schemas import AiSettingsUpdate, JudgeSettingsUpdate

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


@router.get("/api/admin/ai-settings")
def get_admin_ai_settings(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Return AI provider priority and admin-only diagnostics (Groq / DeepSeek)."""
    return get_ai_diagnostics(db)


@router.put("/api/admin/ai-settings")
def update_admin_ai_settings(
    body: AiSettingsUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Update global AI provider priority (admin-only)."""
    set_ai_provider_priority(db, body.priority, updated_by=admin.id)
    return get_ai_diagnostics(db)


@router.get("/api/judge/mode")
def get_public_judge_mode(db: Session = Depends(get_db)):
    """Lightweight public status of active judging mode and sanitized live judge health.

    Does not expose internal infrastructure addresses, ports, or tokens.
    """
    enabled = is_vps_judging_mode(db)
    active_mode = get_active_judge_mode(db)
    vps = probe_vps_judge(timeout=2.0)

    home_total = 0
    home_healthy = 0
    home_available = False
    if not enabled:
        homes = probe_home_judges(timeout=2.0)
        home_total = len(homes)
        home_healthy = sum(1 for h in homes if h.get("available"))
        home_available = home_healthy > 0

    if active_mode == "vps":
        if vps["available"]:
            active_status = "online"
        elif vps["status"] == "degraded":
            active_status = "degraded"
        else:
            active_status = "offline"
    else:
        if home_available:
            active_status = "online" if home_healthy == home_total else "degraded"
        elif home_total == 0:
            active_status = "offline"
        else:
            active_status = "offline"

    return {
        "active_mode": active_mode,
        "active_judge_status": active_status,
        "vps_judging_mode": enabled,
        "vps_configured": vps["configured"],
        "vps_available": vps["available"],
        "vps_status": vps["status"],
        "home_available": home_available,
        "home_healthy_nodes": home_healthy,
        "home_total_nodes": home_total,
        "active_jobs": vps["active_jobs"],
        "queued_jobs": vps["queued_jobs"],
        "max_concurrent_jobs": vps["max_concurrent_jobs"],
        "max_queue_size": vps["max_queue_size"],
        "vps_limits": {
            "max_run_memory_mb": (vps.get("limits") or {}).get("max_run_memory_mb"),
            "cpu_quota_pct": (vps.get("limits") or {}).get("cpu_quota_pct"),
            "network": (vps.get("limits") or {}).get("network"),
        } if vps.get("limits") else {},
        "vps_compiler_notes": vps.get("compiler_notes") or {},
    }
