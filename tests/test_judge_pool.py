import io
import json
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app import config, judge_pool


class _FakeResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_parse_multiple_nodes_csv_and_tokens(monkeypatch):
    monkeypatch.setattr(config, "JUDGE_NODES", "http://10.0.0.1:9000|tok1, http://10.0.0.2:9000|tok2")
    monkeypatch.setattr(config, "JUDGE_SERVER_URL", "http://10.0.0.1:9000")
    monkeypatch.setattr(config, "JUDGE_API_TOKEN", "default_tok")

    nodes = judge_pool.get_judge_nodes()
    assert len(nodes) == 2
    assert nodes[0]["url"] == "http://10.0.0.1:9000"
    assert nodes[0]["token"] == "tok1"
    assert nodes[1]["url"] == "http://10.0.0.2:9000"
    assert nodes[1]["token"] == "tok2"


def test_round_robin_and_failover(monkeypatch):
    monkeypatch.setattr(
        config,
        "JUDGE_NODES",
        json.dumps([
            {"name": "Alpha", "url": "http://node-a:9000", "token": "ta"},
            {"name": "Beta", "url": "http://node-b:9000", "token": "tb"},
        ]),
    )
    monkeypatch.setattr(config, "JUDGE_SERVER_URL", "")
    monkeypatch.setattr(config, "JUDGE_API_TOKEN", "")
    judge_pool._rr_index = 0
    judge_pool._unhealthy_until.clear()

    called = []

    def fake_urlopen(req, timeout=60):
        called.append((req.full_url, req.get_header("X-judge-token")))
        if "node-a" in req.full_url:
            raise ConnectionError("node-a down")
        return _FakeResp({"status": "OK", "verdict": "AC"})

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        res = judge_pool.call_judge_http("/judge", {"language": "cpp17"})
        assert res["verdict"] == "AC"
        assert called[0][0] == "http://node-a:9000/judge"
        assert called[1][0] == "http://node-b:9000/judge"
        assert called[1][1] == "tb"


def test_all_nodes_down_raises_502(monkeypatch):
    monkeypatch.setattr(config, "JUDGE_NODES", "http://node-1:9000,http://node-2:9000")
    monkeypatch.setattr(config, "JUDGE_SERVER_URL", "")
    monkeypatch.setattr(config, "JUDGE_API_TOKEN", "tok")

    with patch("urllib.request.urlopen", side_effect=ConnectionError("offline")):
        with pytest.raises(HTTPException) as exc:
            judge_pool.call_judge_http("/run", {"language": "python3"})
        assert exc.value.status_code == 502
