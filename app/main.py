import re
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy import text

from .config import CORS_ORIGINS, TEST_MODE
from .database import Base, SessionLocal, engine
from .pb_sync import attach_pb_listeners, sync_from_pocketbase
from .routers import auth, backup, comments, contests, discord, exams, leaderboard, notifications, playground, problems, settings, submissions, test_integrity, users
from .test_integrity_worker import start_integrity_worker

# Create new tables
Base.metadata.create_all(bind=engine)

# Auto-migrate any missing columns for existing SQLite database
with engine.connect() as conn:
    # 1. Check problems columns
    try:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(problems)")).fetchall()]
        if "category" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN category VARCHAR(64) DEFAULT 'Chưa phân loại'"))
        if "points" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN points FLOAT DEFAULT 100.0"))
        if "is_public" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN is_public BOOLEAN DEFAULT 1"))
        if "allowed_role" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN allowed_role VARCHAR(64)"))
        if "title_en" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN title_en VARCHAR(200)"))
        if "statement_md_en" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN statement_md_en TEXT"))
        if "subtask_config" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN subtask_config TEXT"))
        if "editorial_md" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN editorial_md TEXT"))
        if "ai_hint_enabled" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN ai_hint_enabled BOOLEAN DEFAULT 0"))
        if "reference_solution_code" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN reference_solution_code TEXT"))
        if "reference_solution_lang" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN reference_solution_lang VARCHAR(16) DEFAULT 'python3'"))
        if "brute_solution_code" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN brute_solution_code TEXT"))
        if "brute_solution_lang" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN brute_solution_lang VARCHAR(16) DEFAULT 'python3'"))
        if "validator_code" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN validator_code TEXT"))
        if "constraints_json" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN constraints_json TEXT"))
        if "checker_type" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN checker_type VARCHAR(24) DEFAULT 'exact'"))
        if "checker_code" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN checker_code TEXT"))
        if "checker_tolerance" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN checker_tolerance FLOAT"))
        if "integrity_status" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN integrity_status VARCHAR(16) DEFAULT 'UNVERIFIED'"))
        if "integrity_hash" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN integrity_hash VARCHAR(64)"))
        if "last_validated_at" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN last_validated_at DATETIME"))
        if "statement_integrity_status" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN statement_integrity_status VARCHAR(16) DEFAULT 'UNVERIFIED'"))
        if "statement_integrity_hash" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN statement_integrity_hash VARCHAR(64)"))
        if "statement_last_validated_at" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN statement_last_validated_at DATETIME"))
        if "target_test_count" not in cols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN target_test_count INTEGER"))
        # Allow duplicate problem codes distinguished by id
        idxs = conn.execute(text("PRAGMA index_list(problems)")).fetchall()
        for idx_row in idxs:
            if idx_row[1] == "ix_problems_code" and idx_row[2] == 1:
                conn.execute(text("DROP INDEX IF EXISTS ix_problems_code"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_problems_code ON problems (code)"))
        conn.commit()
    except Exception as e:
        print(f"[migration warning] problems: {e}")

    # 2. Check submissions columns
    try:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(submissions)")).fetchall()]
        if "contest_id" not in cols:
            conn.execute(text("ALTER TABLE submissions ADD COLUMN contest_id INTEGER"))
        if "verdict_source" not in cols:
            conn.execute(text("ALTER TABLE submissions ADD COLUMN verdict_source VARCHAR(16) DEFAULT 'client'"))
        if "score" not in cols:
            conn.execute(text("ALTER TABLE submissions ADD COLUMN score FLOAT"))
        if "subtask_results" not in cols:
            conn.execute(text("ALTER TABLE submissions ADD COLUMN subtask_results TEXT"))
        if "is_shared" not in cols:
            conn.execute(text("ALTER TABLE submissions ADD COLUMN is_shared BOOLEAN DEFAULT 0"))
        conn.commit()
    except Exception as e:
        print(f"[migration warning] submissions: {e}")

    # 2c. Check contest_violations columns
    try:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(contest_violations)")).fetchall()]
        if cols and "is_unlocked" not in cols:
            conn.execute(text("ALTER TABLE contest_violations ADD COLUMN is_unlocked BOOLEAN DEFAULT 0"))
            conn.commit()
    except Exception as e:
        print(f"[migration warning] contest_violations: {e}")

    # 2b. Check test_cases columns
    try:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(test_cases)")).fetchall()]
        if "subtask" not in cols:
            conn.execute(text("ALTER TABLE test_cases ADD COLUMN subtask INTEGER"))
        if "integrity_status" not in cols:
            conn.execute(text("ALTER TABLE test_cases ADD COLUMN integrity_status VARCHAR(16) DEFAULT 'UNVERIFIED'"))
        if "is_quarantined" not in cols:
            conn.execute(text("ALTER TABLE test_cases ADD COLUMN is_quarantined BOOLEAN DEFAULT 0"))
        if "content_hash" not in cols:
            conn.execute(text("ALTER TABLE test_cases ADD COLUMN content_hash VARCHAR(64)"))
        if "last_validated_at" not in cols:
            conn.execute(text("ALTER TABLE test_cases ADD COLUMN last_validated_at DATETIME"))
        if "validation_detail" not in cols:
            conn.execute(text("ALTER TABLE test_cases ADD COLUMN validation_detail TEXT"))
        conn.commit()
    except Exception as e:
        print(f"[migration warning] test_cases: {e}")

    # 3. Check users columns
    try:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(users)")).fetchall()]
        if "is_banned" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN is_banned BOOLEAN DEFAULT 0"))
        if "team_role" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN team_role VARCHAR(64) DEFAULT 'Khác'"))
        if "is_approved" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN is_approved BOOLEAN DEFAULT 1"))
        if "locked_until" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN locked_until DATETIME"))
        if "about_me" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN about_me TEXT DEFAULT ''"))
        if "avatar_url" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN avatar_url TEXT"))
        if "pending_avatar_url" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN pending_avatar_url TEXT"))
        if "must_change_password" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN must_change_password BOOLEAN DEFAULT 0"))
        if "display_name" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN display_name VARCHAR(64)"))
        if "pending_username" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN pending_username VARCHAR(32)"))
        if "pending_display_name" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN pending_display_name VARCHAR(64)"))
        if "google_sub" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN google_sub VARCHAR(128)"))
        if "google_email" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN google_email VARCHAR(255)"))
        if "public_favourites" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN public_favourites BOOLEAN DEFAULT 0"))
        if "active_session_token" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN active_session_token VARCHAR(64)"))
        if "custom_templates" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN custom_templates TEXT"))
        if "comment_muted_until" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN comment_muted_until DATETIME"))
        if "two_factor_enabled" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN two_factor_enabled BOOLEAN DEFAULT 0"))
        if "totp_enabled" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN totp_enabled BOOLEAN DEFAULT 0"))
        if "totp_secret" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN totp_secret VARCHAR(64)"))
        if "pending_totp_secret" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN pending_totp_secret VARCHAR(64)"))
        if "zalo_2fa_enabled" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN zalo_2fa_enabled BOOLEAN DEFAULT 0"))
        if "zalo_chat_id" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN zalo_chat_id VARCHAR(64)"))
        if "zalo_link_code" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN zalo_link_code VARCHAR(32)"))
        if "two_factor_backup_codes" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN two_factor_backup_codes TEXT"))
        if "age_band" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN age_band VARCHAR(16) DEFAULT 'unknown'"))
        if "public_profile" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN public_profile BOOLEAN DEFAULT 1"))
        if "privacy_policy_version" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN privacy_policy_version VARCHAR(32)"))
        if "terms_version" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN terms_version VARCHAR(32)"))
        if "guardian_acknowledged" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN guardian_acknowledged BOOLEAN DEFAULT 0"))
        if "processing_restricted" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN processing_restricted BOOLEAN DEFAULT 0"))
        conn.commit()
    except Exception as e:
        print(f"[migration warning] users: {e}")

    # 4. Check contests & exams columns
    for tbl in ("contests", "exams"):
        try:
            cols = [row[1] for row in conn.execute(text(f"PRAGMA table_info({tbl})")).fetchall()]
            if "allowed_role" not in cols:
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN allowed_role VARCHAR(64)"))
            if tbl == "contests" and "reminded_15m" not in cols:
                conn.execute(text("ALTER TABLE contests ADD COLUMN reminded_15m BOOLEAN DEFAULT 0"))
            if tbl == "exams" and "publish_at" not in cols:
                conn.execute(text("ALTER TABLE exams ADD COLUMN publish_at DATETIME"))
            conn.commit()
        except Exception as e:
            print(f"[migration warning] {tbl}: {e}")

    # 5. Check problems.publish_at
    try:
        pcols = [row[1] for row in conn.execute(text("PRAGMA table_info(problems)")).fetchall()]
        if "publish_at" not in pcols:
            conn.execute(text("ALTER TABLE problems ADD COLUMN publish_at DATETIME"))
            conn.commit()
    except Exception as e:
        print(f"[migration warning] problems.publish_at: {e}")

    # 5. Check comments columns
    try:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(comments)")).fetchall()]
        if "is_approved" not in cols:
            conn.execute(text("ALTER TABLE comments ADD COLUMN is_approved BOOLEAN DEFAULT 1"))
        conn.commit()
    except Exception as e:
        print(f"[migration warning] comments: {e}")

    # 5b. Check problem_bookmarks.is_public
    try:
        cols_bm = [row[1] for row in conn.execute(text("PRAGMA table_info(problem_bookmarks)")).fetchall()]
        if "is_public" not in cols_bm:
            conn.execute(text("ALTER TABLE problem_bookmarks ADD COLUMN is_public BOOLEAN DEFAULT 0"))
            conn.commit()
    except Exception as e:
        print(f"[migration warning] problem_bookmarks.is_public: {e}")

    # 6. Normalize exam titles according to: '<Round> | <SchoolYear> | Tỉnh / Thành phố <Province>'
    try:
        round_map = {
            "Tuyển sinh 10 Chuyên": "TS10",
            "HSG THCS": "HSG THCS",
            "HSG THPT": "HSG THPT",
            "HSG Quốc gia": "HSG Quốc gia",
            "Chọn Đội tuyển": "Chọn ĐT",
            "Đề luyện Đội tuyển": "Đề luyện Đội tuyển",
            "Olympic 30/4": "Olympic 30/4",
            "Tin học trẻ": "Tin học trẻ",
            "Duyên hải Bắc Bộ": "Duyên hải Bắc Bộ",
            "Trại hè Hùng Vương": "Trại hè Hùng Vương",
        }
        exam_rows = conn.execute(text("SELECT id, code, title, category, scope, organizer, year, description FROM exams")).fetchall()
        for r in exam_rows:
            eid, code, title, cat, scope, org, yr, desc = r
            if title and " | " in title:
                continue
            round_label = round_map.get(cat, cat or "HSG")
            desc_str = desc or ""
            full_str = f"{title or ''} {desc_str} {code or ''}"
            sy_match = re.search(r"(20\d\d)\s*[-–/]\s*(20\d\d)", full_str)
            if sy_match:
                y1, y2 = int(sy_match.group(1)), int(sy_match.group(2))
                sy_str = f"{y1} - {y2}"
            else:
                yr_short = re.search(r"(\d\d)(\d\d)", code or "")
                if yr_short and int(yr_short.group(2)) - int(yr_short.group(1)) == 1:
                    y1 = 2000 + int(yr_short.group(1))
                    y2 = 2000 + int(yr_short.group(2))
                    sy_str = f"{y1} - {y2}"
                elif "2027" in full_str:
                    sy_str = "2026 - 2027"
                else:
                    y2 = int(yr or 2026)
                    sy_str = f"{y2 - 1} - {y2}"

            prov_candidate = scope if scope not in ("Không xác định", "Toàn quốc", "Lê Văn Tám", "", None) else (org if org not in ("Không xác định", "Toàn quốc", "Lê Văn Tám", "", None) else "Quảng Ninh")
            prov = re.sub(r"^(?:Tỉnh|Thành phố|TP\.?)\s*", "", prov_candidate or "Quảng Ninh", flags=re.I).strip()
            if prov.lower().startswith("trường"):
                prov = "Quảng Ninh"
            org_display = f"Tỉnh / Thành phố {prov}" if prov not in ("Toàn quốc", "Không xác định") else prov
            new_title = f"{round_label} | {sy_str} | {org_display}"

            clean_scope = prov if prov not in ("Toàn quốc", "Không xác định") else (scope or "Toàn quốc")
            clean_org = "Trường THCS Lê Văn Tám" if org in ("Lê Văn Tám", "Không xác định", "", None) else org

            conn.execute(
                text("UPDATE exams SET title = :title, scope = :scope, organizer = :org WHERE id = :id"),
                {"title": new_title, "scope": clean_scope, "org": clean_org, "id": eid}
            )
        conn.commit()
    except Exception as e:
        print(f"[migration warning] exam titles: {e}")

app = FastAPI(title="School OJ API", version="1.1.0")
if not TEST_MODE:
    sync_from_pocketbase(SessionLocal)
    attach_pb_listeners(SessionLocal)
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_no_cache_headers(request, call_next):
    """Prevent shared network proxies or browsers from caching authenticated API responses,
    and enforce brief maintenance mode during atomic production database restore swaps.
    """
    from fastapi.responses import JSONResponse
    from .backup_service import is_maintenance_mode

    if is_maintenance_mode() and not (
        request.url.path == "/api/health" or request.url.path.startswith("/api/admin/backups")
    ):
        return JSONResponse(
            status_code=503,
            content={"detail": "Database restoration maintenance in progress. Please retry shortly."},
        )

    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        response.headers["Pragma"] = "no-cache"
        vary = response.headers.get("Vary", "")
        if "Authorization" not in vary:
            response.headers["Vary"] = f"{vary}, Authorization".strip(", ")
    return response

for r in (auth, backup, problems, contests, exams, submissions, leaderboard, users, comments, playground, discord, notifications, settings, test_integrity):
    app.include_router(r.router)

if not TEST_MODE:
    start_integrity_worker()


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/status")
def system_status():
    import time
    import urllib.request
    import urllib.error
    from . import config as settings
    from .database import SessionLocal

    class _R:
        def __init__(self, c):
            self.status_code = c

    class httpx:  # tiny stdlib shim
        @staticmethod
        def get(url, timeout=3.0):
            try:
                with urllib.request.urlopen(url, timeout=timeout) as r:
                    return _R(r.status)
            except urllib.error.HTTPError as e:
                return _R(e.code)

    services = [
        {"name": "Backend API", "service_key": "backend_api", "status": "ok", "latency_ms": 0, "detail_code": "service_ok", "detail": "FastAPI operational"}
    ]

    # SQLite check
    t0 = time.perf_counter()
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
        services.append({
            "name": "SQLite Database",
            "service_key": "sqlite_db",
            "status": "ok",
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "detail_code": "db_ok",
            "detail": "Database connected",
        })
    except Exception:
        services.append({
            "name": "SQLite Database",
            "service_key": "sqlite_db",
            "status": "down",
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "detail_code": "db_error",
            "detail": "Database connection failed",
        })

    # Judge availability (Home Docker Judge pool + Temporary VPS Fallback Judge)
    # Sanitized for public viewing: never leak internal IPs, hostnames, ports, or tokens.
    from .judge_pool import get_judge_nodes, is_vps_judging_mode, probe_vps_judge

    with SessionLocal() as _sdb:
        vps_mode_enabled = is_vps_judging_mode(_sdb)
    active_judging_mode = "vps" if vps_mode_enabled else "home"

    vps_probe = probe_vps_judge(timeout=3.0)
    if vps_probe["configured"] or vps_mode_enabled:
        vps_detail_code = "vps_ready" if vps_probe["available"] else (
            "vps_not_configured" if vps_probe["status"] == "not_configured" else "vps_unavailable"
        )
        services.append({
            "name": "VPS Judge (Fallback)",
            "service_key": "vps_judge",
            "status": "ok" if vps_probe["available"] else ("down" if vps_probe["status"] in ("down", "not_configured") else "degraded"),
            "latency_ms": vps_probe["latency_ms"] or 0,
            "detail_code": vps_detail_code,
            "active": vps_mode_enabled,
            "active_jobs": vps_probe["active_jobs"],
            "queued_jobs": vps_probe["queued_jobs"],
            "max_concurrent_jobs": vps_probe["max_concurrent_jobs"],
            "max_queue_size": vps_probe["max_queue_size"],
            "detail": (
                f"Sandbox ready • {vps_probe['active_jobs']}/{vps_probe['max_concurrent_jobs']} active • {vps_probe['queued_jobs']}/{vps_probe['max_queue_size']} queued"
                if vps_probe["available"]
                else "VPS judge currently unavailable"
            ),
        })

    judge_nodes = get_judge_nodes()
    home_healthy_count = 0
    for idx, node in enumerate(judge_nodes, 1):
        t0 = time.perf_counter()
        label = f"Docker Judge #{idx}" if len(judge_nodes) > 1 else "Docker Judge"
        try:
            r = httpx.get(f"{node['url'].rstrip('/')}/health", timeout=3.0)
            is_ok = r.status_code < 400
            if is_ok:
                home_healthy_count += 1
            services.append({
                "name": label,
                "service_key": f"home_judge_{idx}",
                "status": "ok" if is_ok else ("standby" if vps_mode_enabled else "degraded"),
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "detail_code": "judge_online" if is_ok else ("judge_standby" if vps_mode_enabled else "judge_degraded"),
                "detail": "Online" if is_ok else ("Standby (VPS Judging Mode active)" if vps_mode_enabled else "Degraded"),
            })
        except Exception:
            services.append({
                "name": label,
                "service_key": f"home_judge_{idx}",
                "status": "standby" if vps_mode_enabled else "down",
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "detail_code": "judge_standby" if vps_mode_enabled else "judge_offline",
                "detail": "Offline (Standby — VPS Judging Mode active)" if vps_mode_enabled else "Judge node unreachable",
            })

    # PocketBase check
    t0 = time.perf_counter()
    pb_url = (settings.POCKETBASE_URL or "http://127.0.0.1:8090")
    try:
        r = httpx.get(f"{pb_url.rstrip('/')}/api/health", timeout=3.0)
        services.append({
            "name": "PocketBase",
            "service_key": "pocketbase",
            "status": "ok" if r.status_code < 400 else "degraded",
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "detail_code": "service_ok" if r.status_code < 400 else "service_degraded",
            "detail": f"HTTP {r.status_code}",
        })
    except Exception:
        services.append({
            "name": "PocketBase",
            "service_key": "pocketbase",
            "status": "down",
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "detail_code": "service_unreachable",
            "detail": "Sync service unreachable",
        })

    if vps_mode_enabled:
        active_judge_status = "online" if vps_probe["available"] else ("degraded" if vps_probe["status"] == "degraded" else "offline")
    else:
        active_judge_status = (
            "online"
            if home_healthy_count > 0 and home_healthy_count == len(judge_nodes)
            else ("degraded" if home_healthy_count > 0 else "offline")
        )

    overall = "ok"
    if any(s["status"] == "down" for s in services):
        overall = "degraded"
    return {
        "overall": overall,
        "active_judging_mode": active_judging_mode,
        "active_judge_status": active_judge_status,
        "vps_judging_mode": vps_mode_enabled,
        "vps_judge": {
            "configured": vps_probe["configured"],
            "available": vps_probe["available"],
            "status": vps_probe["status"],
            "active_jobs": vps_probe["active_jobs"],
            "queued_jobs": vps_probe["queued_jobs"],
            "max_concurrent_jobs": vps_probe["max_concurrent_jobs"],
            "max_queue_size": vps_probe["max_queue_size"],
            "limits": {
                "max_run_memory_mb": (vps_probe.get("limits") or {}).get("max_run_memory_mb"),
                "cpu_quota_pct": (vps_probe.get("limits") or {}).get("cpu_quota_pct"),
            } if vps_probe.get("limits") else {},
        },
        "services": services,
    }


def _scheduler_loop():
    import time
    from datetime import datetime, timedelta
    from .database import SessionLocal
    from .models import Problem, Exam, Contest
    from .routers.notifications import broadcast_notification

    while True:
        try:
            now = datetime.utcnow()
            with SessionLocal() as db:
                # 1. Auto-publish scheduled problems
                due_probs = (
                    db.query(Problem)
                    .filter(Problem.publish_at.isnot(None), Problem.publish_at <= now)
                    .all()
                )
                for p in due_probs:
                    p.is_public = True
                    p.publish_at = None

                # 2. Auto-publish scheduled exams
                due_exams = (
                    db.query(Exam)
                    .filter(Exam.publish_at.isnot(None), Exam.publish_at <= now)
                    .all()
                )
                for ex in due_exams:
                    ex.is_public = True
                    ex.publish_at = None

                # 3. 15-minute contest reminder
                soon = now + timedelta(minutes=15)
                due_contests = (
                    db.query(Contest)
                    .filter(
                        Contest.is_public == True,
                        Contest.reminded_15m == False,
                        Contest.start_time > now,
                        Contest.start_time <= soon,
                    )
                    .all()
                )
                for c in due_contests:
                    c.reminded_15m = True
                    try:
                        broadcast_notification(
                            db,
                            title=f"⏰ Kỳ thi sắp bắt đầu: {c.title}",
                            body="Kỳ thi sẽ bắt đầu trong vòng 15 phút nữa. Hãy chuẩn bị sẵn sàng!",
                            url=f"/contests/{c.id}",
                        )
                    except Exception as ne:
                        print(f"[scheduler] notify error: {ne}")

                if due_probs or due_exams or due_contests:
                    db.commit()
        except Exception as e:
            print(f"[scheduler] loop error: {e}")
        time.sleep(60)


import threading as _threading
if not TEST_MODE:
    _scheduler_thread = _threading.Thread(target=_scheduler_loop, daemon=True)
    _scheduler_thread.start()
