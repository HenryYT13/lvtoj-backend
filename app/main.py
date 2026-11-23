from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy import text

from .config import CORS_ORIGINS
from .database import Base, SessionLocal, engine
from .pb_sync import attach_pb_listeners, sync_from_pocketbase
from .routers import auth, backup, comments, contests, discord, exams, leaderboard, notifications, playground, problems, submissions, users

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
        conn.commit()
    except Exception as e:
        print(f"[migration warning] users: {e}")

    # 4. Check contests & exams columns
    for tbl in ("contests", "exams"):
        try:
            cols = [row[1] for row in conn.execute(text(f"PRAGMA table_info({tbl})")).fetchall()]
            if "allowed_role" not in cols:
                conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN allowed_role VARCHAR(64)"))
            conn.commit()
        except Exception as e:
            print(f"[migration warning] {tbl}: {e}")

    # 5. Check comments columns
    try:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(comments)")).fetchall()]
        if "is_approved" not in cols:
            conn.execute(text("ALTER TABLE comments ADD COLUMN is_approved BOOLEAN DEFAULT 1"))
        conn.commit()
    except Exception as e:
        print(f"[migration warning] comments: {e}")

app = FastAPI(title="School OJ API", version="1.1.0")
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
    """Prevent shared network proxies or browsers from caching authenticated API responses."""
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        response.headers["Pragma"] = "no-cache"
        vary = response.headers.get("Vary", "")
        if "Authorization" not in vary:
            response.headers["Vary"] = f"{vary}, Authorization".strip(", ")
    return response

for r in (auth, backup, problems, contests, exams, submissions, leaderboard, users, comments, playground, discord, notifications):
    app.include_router(r.router)


@app.get("/api/health")
def health():
    return {"status": "ok"}
