from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlalchemy import text

from .config import CORS_ORIGINS
from .database import Base, engine
from .routers import auth, comments, contests, exams, leaderboard, problems, submissions, users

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
        conn.commit()
    except Exception as e:
        print(f"[migration warning] problems: {e}")

    # 2. Check submissions columns
    try:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(submissions)")).fetchall()]
        if "contest_id" not in cols:
            conn.execute(text("ALTER TABLE submissions ADD COLUMN contest_id INTEGER"))
        conn.commit()
    except Exception as e:
        print(f"[migration warning] submissions: {e}")

    # 3. Check users columns
    try:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(users)")).fetchall()]
        if "is_banned" not in cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN is_banned BOOLEAN DEFAULT 0"))
        conn.commit()
    except Exception as e:
        print(f"[migration warning] users: {e}")

app = FastAPI(title="School OJ API", version="1.1.0")
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

for r in (auth, problems, contests, exams, submissions, leaderboard, users, comments):
    app.include_router(r.router)


@app.get("/api/health")
def health():
    return {"status": "ok"}
