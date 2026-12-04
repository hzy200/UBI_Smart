"""LangSmith 能力用例的隔离重跑。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))

from langsmith_suite import run_with_retries  # noqa: E402


def test_first_attempt_pass_does_not_retry() -> None:
    """首轮通过即停止、不重试，attempts 记为 1。"""
    calls = 0

    def run_case():
        """计数并返回通过结果。"""
        nonlocal calls
        calls += 1
        return {"passed": True}

    result = run_with_retries(run_case, retries=2)

    assert result["passed"] is True
    assert result["attempts"] == 1
    assert result["first_attempt_passed"] is True
    assert result["recovered_on_retry"] is False
    assert calls == 1


def test_failed_case_recovers_on_retry() -> None:
    """首轮失败后第二轮通过，标记 recovered 并保留首轮结果。"""
    calls = 0

    def run_case():
        """首次失败、第二次通过。"""
        nonlocal calls
        calls += 1
        return {
            "passed": calls >= 2,
            "verdict": "passed" if calls >= 2 else "failed",
            "detail": "second" if calls >= 2 else "first boom",
        }

    result = run_with_retries(run_case, retries=2)

    assert result["passed"] is True
    assert result["attempts"] == 2
    assert result["first_attempt_passed"] is False
    assert result["first_attempt"]["verdict"] == "failed"
    assert result["first_attempt"]["detail"] == "first boom"
    assert result["recovered_on_retry"] is True
    assert calls == 2


def test_retries_are_bounded() -> None:
    """一直失败时重试次数有上限（1 加 retries）。"""
    calls = 0

    def run_case():
        """始终返回失败。"""
        nonlocal calls
        calls += 1
        return {"passed": False}

    result = run_with_retries(run_case, retries=2)

    assert result["passed"] is False
    assert result["attempts"] == 3
    assert result["first_attempt_passed"] is False
    assert result["recovered_on_retry"] is False
    assert calls == 3
