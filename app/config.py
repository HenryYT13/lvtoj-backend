import os
import secrets
import sys
import tempfile
from urllib.parse import urlsplit

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_ENV_PATH = os.path.join(_BACKEND_DIR, ".env")
# pytest imports test modules (and therefore this module) before running fixtures.
# Never permit a pytest process to fall through to the production .env.
TEST_MODE = os.getenv("LVTOJ_TEST_MODE", "").strip() == "1"
if "pytest" in sys.modules and not TEST_MODE:
    raise RuntimeError("Unsafe pytest configuration: load the repository conftest.py before importing app.config")

if TEST_MODE:
    # Always create a fresh directory ourselves; never trust a caller-supplied
    # DATABASE_URL or backup path, which could refer to production.
    _test_temp = tempfile.TemporaryDirectory(prefix="lvtoj-pytest-")
    TEST_DATA_DIR = _test_temp.name
    _test_settings = {
        "DATABASE_URL": "sqlite:///" + os.path.join(TEST_DATA_DIR, "oj.db"),
        "BACKUP_LOCAL_DIR": os.path.join(TEST_DATA_DIR, "backups"),
        "SECRET_KEY": secrets.token_hex(32),
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD": "admin123",
        "CORS_ORIGINS": "http://localhost:5173",
        "PUBLIC_BASE_URL": "http://localhost:8000",
        "DEFAULT_TEST_COUNT": "40",
        "MAX_TEST_COUNT": "100",
        "TESTGEN_BATCH_SIZE_MIN": "5",
        "TESTGEN_BATCH_SIZE_MAX": "10",
        "TESTGEN_MAX_BATCH_ROUNDS": "12",
        "TESTGEN_MAX_ATTEMPTS": "5",
        "DISABLE_TEST_INTEGRITY_WORKER": "1",
    }
    for _name in (
        "POCKETBASE_URL", "POCKETBASE_ADMIN_EMAIL", "POCKETBASE_ADMIN_PASSWORD",
        "POCKETBASE_BACKUP_EMAIL", "POCKETBASE_BACKUP_PASSWORD",
        "BACKUP_ENCRYPTION_KEY", "BACKUP_ASSET_DIRS", "BACKUP_SECONDARY_DIR",
        "BACKUP_INSTANCE_NAME", "POCKETBASE_BACKUP_COLLECTION",
        "GROQ_API_KEY", "DEEPSEEK_API_KEY", "JUDGE_SERVER_URL", "JUDGE_NODES",
        "JUDGE_API_TOKEN", "VPS_JUDGE_URL", "VPS_JUDGE_TOKEN",
        "GOOGLE_CLIENT_ID", "DISCORD_WEBHOOK_URL", "DISCORD_BOT_TOKEN",
        "DISCORD_CHANNEL_ID", "DISCORD_PING_USER_ID", "DISCORD_PUBLIC_KEY",
        "VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY", "ZALO_BOT_TOKEN",
    ):
        _test_settings[_name] = ""
    os.environ.update(_test_settings)
elif os.path.exists(_ENV_PATH):
    try:
        with open(_ENV_PATH, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if not _line or _line.startswith("#") or "=" not in _line:
                    continue
                _k, _v = _line.split("=", 1)
                _k, _v = _k.strip(), _v.strip()
                if _k and _k not in os.environ:
                    os.environ[_k] = _v
    except Exception:
        pass

SECRET_KEY = os.getenv("SECRET_KEY", "").strip()
if len(SECRET_KEY.encode()) < 32 or SECRET_KEY == "replace-with-output-of-openssl-rand-hex-32":
    raise RuntimeError("Set a random SECRET_KEY of at least 32 bytes")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "10080"))  # 7 days
_DEFAULT_DB_PATH = os.path.join(_BACKEND_DIR, "data", "oj.db")

DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{_DEFAULT_DB_PATH}")
def _cors_origins(raw: str) -> list[str]:
    origins = []
    for value in raw.split(","):
        origin = value.strip().rstrip("/")
        if not origin:
            continue
        url = urlsplit(origin)
        local = url.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not url.hostname or url.username is not None or "*" in origin
                or origin != f"{url.scheme}://{url.netloc}"
                or url.scheme not in ({"https", "http"} if local else {"https"})
                or url.port == 0 or any(ch.isspace() for ch in origin)):
            raise ValueError("Invalid CORS_ORIGINS entry")
        origins.append(origin)
    return origins


CORS_ORIGINS = _cors_origins(os.getenv("CORS_ORIGINS", "http://localhost:5173"))
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://1gw.gwai.cloud/v1")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-v4.1-flash")
RANKING_ENABLED = os.getenv("RANKING_ENABLED", "true").strip().lower() in ("1", "true", "yes")
JUDGE_NODES = os.getenv("JUDGE_NODES", "").strip()
_RAW_JUDGE_URL = os.getenv("JUDGE_SERVER_URL", "").strip()
JUDGE_SERVER_URL = _RAW_JUDGE_URL.split(",")[0].strip().rstrip("/") if _RAW_JUDGE_URL else (
    JUDGE_NODES.split(",")[0].split("|")[0].strip().rstrip("/") if JUDGE_NODES and not JUDGE_NODES.startswith("[") else ""
)
JUDGE_API_TOKEN = os.getenv("JUDGE_API_TOKEN", "").strip()
VPS_JUDGE_URL = os.getenv("VPS_JUDGE_URL", "").strip().rstrip("/")
VPS_JUDGE_TOKEN = os.getenv("VPS_JUDGE_TOKEN", "").strip()
POCKETBASE_URL = os.getenv("POCKETBASE_URL", "").strip().rstrip("/")
POCKETBASE_ADMIN_EMAIL = os.getenv("POCKETBASE_ADMIN_EMAIL", "").strip()
POCKETBASE_ADMIN_PASSWORD = os.getenv("POCKETBASE_ADMIN_PASSWORD", "").strip()
POCKETBASE_BACKUP_EMAIL = os.getenv("POCKETBASE_BACKUP_EMAIL", "").strip() or POCKETBASE_ADMIN_EMAIL
POCKETBASE_BACKUP_PASSWORD = os.getenv("POCKETBASE_BACKUP_PASSWORD", "").strip() or POCKETBASE_ADMIN_PASSWORD
BACKUP_ENCRYPTION_KEY = os.getenv("BACKUP_ENCRYPTION_KEY", "").strip()
BACKUP_LOCAL_DIR = os.getenv("BACKUP_LOCAL_DIR", os.path.join(_BACKEND_DIR, "data", "backups")).strip()
BACKUP_ASSET_DIRS = [p.strip() for p in os.getenv("BACKUP_ASSET_DIRS", "").split(",") if p.strip()]
BACKUP_SECONDARY_DIR = os.getenv("BACKUP_SECONDARY_DIR", "").strip()
BACKUP_INSTANCE_NAME = os.getenv("BACKUP_INSTANCE_NAME", "").strip()
POCKETBASE_BACKUP_COLLECTION = os.getenv("POCKETBASE_BACKUP_COLLECTION", "lvt_database_backups").strip() or "lvt_database_backups"

# Test Case Generation Single Source of Truth
DEFAULT_TEST_COUNT = max(1, min(100, int(os.getenv("DEFAULT_TEST_COUNT", "40"))))
MAX_TEST_COUNT = max(DEFAULT_TEST_COUNT, min(200, int(os.getenv("MAX_TEST_COUNT", "100"))))
TESTGEN_BATCH_SIZE_MIN = max(1, int(os.getenv("TESTGEN_BATCH_SIZE_MIN", "5")))
TESTGEN_BATCH_SIZE_MAX = max(TESTGEN_BATCH_SIZE_MIN, int(os.getenv("TESTGEN_BATCH_SIZE_MAX", "10")))
TESTGEN_MAX_BATCH_ROUNDS = max(2, int(os.getenv("TESTGEN_MAX_BATCH_ROUNDS", "12")))
TESTGEN_MAX_ATTEMPTS = max(1, int(os.getenv("TESTGEN_MAX_ATTEMPTS", "5")))
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_PING_USER_ID = os.getenv("DISCORD_PING_USER_ID", "").strip()
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
DISCORD_CHANNEL_ID = os.getenv("DISCORD_CHANNEL_ID", "").strip()
DISCORD_PUBLIC_KEY = os.getenv("DISCORD_PUBLIC_KEY", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://oj.api.thetechdude.io.vn").strip().rstrip("/")
VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY", "").strip()
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "").strip()
VAPID_CLAIM_EMAIL = os.getenv("VAPID_CLAIM_EMAIL", "mailto:admin@thetechdude.io.vn").strip()
ZALO_BOT_TOKEN = os.getenv("ZALO_BOT_TOKEN", "").strip()
ZALO_BOT_NAME = os.getenv("ZALO_BOT_NAME", "LVTOJ Bot").strip()


