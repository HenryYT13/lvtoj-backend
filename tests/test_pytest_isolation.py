"""Regression checks for the safety boundary around the entire pytest suite."""
import os
import socket
import sys
from pathlib import Path

import pytest

from app import config
from app.database import engine


def test_pytest_database_and_services_are_isolated():
    assert config.TEST_MODE
    root = Path(config.TEST_DATA_DIR).resolve()
    assert Path(engine.url.database).resolve() == root / "oj.db"
    assert config.DATABASE_URL == "sqlite:///" + str(root / "oj.db")
    assert Path(config.BACKUP_LOCAL_DIR).resolve() == root / "backups"
    assert not config.BACKUP_ASSET_DIRS
    assert not config.BACKUP_SECONDARY_DIR
    for name in (
        "POCKETBASE_URL", "POCKETBASE_ADMIN_EMAIL", "POCKETBASE_ADMIN_PASSWORD",
        "GROQ_API_KEY", "DEEPSEEK_API_KEY", "JUDGE_SERVER_URL", "JUDGE_NODES",
        "VPS_JUDGE_URL", "DISCORD_WEBHOOK_URL", "ZALO_BOT_TOKEN",
    ):
        assert not getattr(config, name)
    assert os.environ["DISABLE_TEST_INTEGRITY_WORKER"] == "1"


def test_pytest_guard_blocks_ip_network_but_allows_local_socketpair():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        # Fire the same audit event without making an actual connection.
        with pytest.raises(RuntimeError, match="network access is disabled"):
            sys.audit("socket.connect", sock, ("127.0.0.1", 443))
    with pytest.raises(RuntimeError, match="lookup is disabled"):
        sys.audit("socket.getaddrinfo", "example.invalid", 443, 0, 0, 0)
    left, right = socket.socketpair()
    try:
        left.sendall(b"ok")
        assert right.recv(2) == b"ok"
    finally:
        left.close()
        right.close()
