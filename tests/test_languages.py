import importlib.util
import os
import sys

import pytest
from pydantic import ValidationError

from app.schemas import SubmissionCreate, SubmissionJudgeCreate

_JUDGE_SERVER_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "judge-worker", "judge_server.py")
)
_SPEC = importlib.util.spec_from_file_location("judge_server", _JUDGE_SERVER_PATH)
judge_server = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
sys.modules["judge_server"] = judge_server
_SPEC.loader.exec_module(judge_server)


def test_schemas_accept_all_supported_languages():
    for lang in ("cpp14", "cpp14_themis", "cpp17", "cpp17_themis", "cpp20", "cpp20_themis", "cpp26", "cpp26_themis", "python3"):
        sc = SubmissionCreate(
            problem_id=1,
            language=lang,
            source_code="int main(){return 0;}",
            verdict="AC",
            execution_time_ms=10,
            passed_tests=1,
            total_tests=1,
        )
        sj = SubmissionJudgeCreate(
            problem_id=1,
            language=lang,
            source_code="int main(){return 0;}",
        )
        assert sc.language == lang
        assert sj.language == lang


def test_schemas_reject_unsupported_languages():
    for bad in ("cpp11", "cpp23", "java", "rust", "c"):
        with pytest.raises(ValidationError):
            SubmissionCreate(
                problem_id=1,
                language=bad,
                source_code="int main(){return 0;}",
                verdict="AC",
                execution_time_ms=10,
                passed_tests=1,
                total_tests=1,
            )


def test_judge_server_language_flags():
    assert judge_server.CPP_STANDARDS == {
        "cpp14": "-std=c++14",
        "cpp14_themis": "-std=c++14",
        "cpp17": "-std=c++17",
        "cpp17_themis": "-std=c++17",
        "cpp20": "-std=c++20",
        "cpp20_themis": "-std=c++20",
        "cpp26": "-std=c++26",
        "cpp26_themis": "-std=c++26",
    }
    assert judge_server.CPP_EXTRA_FLAGS == {
        "cpp14_themis": ["-s", "-static", "-lm"],
        "cpp17_themis": ["-s", "-static", "-lm"],
        "cpp20_themis": ["-s", "-static", "-lm"],
        "cpp26_themis": ["-s", "-static", "-lm"],
    }
    assert judge_server.SUPPORTED_LANGUAGES == {
        "cpp14", "cpp14_themis", "cpp17", "cpp17_themis", "cpp20", "cpp20_themis", "cpp26", "cpp26_themis", "python3"
    }
    assert set(judge_server.health()["languages"]) == {
        "cpp14", "cpp14_themis", "cpp17", "cpp17_themis", "cpp20", "cpp20_themis", "cpp26", "cpp26_themis", "python3"
    }
