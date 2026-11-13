"""按复杂度与历史选择 worker 模型层级。"""

from __future__ import annotations

from ubismart.orchestrator.model_policy import should_escalate


def _samples(role: str, count: int, *, tokens: int, status: str = "success"):
    return [
        {
            "role": role,
            "task_type": "orchestrated_implement",
            "input_tokens": tokens,
            "output_tokens": 0,
            "status": status,
        }
        for _ in range(count)
    ]


def test_retry_always_escalates() -> None:
    decision = should_escalate({"role": "explore"}, attempt=2)
    assert decision.escalate is True
    assert decision.reason == "retry"


def test_simple_explore_stays_cheap() -> None:
    decision = should_escalate({"role": "explore"}, attempt=1)
    assert decision.escalate is False


def test_multi_dir_sequential_implement_escalates() -> None:
    task = {
        "role": "implement",
        "write_scope": ["app/a.py", "pkg/b.py"],
        "stage": 1,
    }
    decision = should_escalate(task, attempt=1)
    assert decision.escalate is True
    assert "multi-dir-scope" in decision.reason
    assert "sequential-wave" in decision.reason


def test_single_dir_implement_stays_standard() -> None:
    task = {
        "role": "implement",
        "write_scope": ["app/a.py"],
        "stage": 0,
    }
    assert should_escalate(task, attempt=1).escalate is False


def test_unbounded_implement_escalates() -> None:
    task = {
        "role": "implement",
        "write_scope": ["app/a.py"],
        "branching": "unbounded",
        "stage": 1,
    }
    assert should_escalate(task, attempt=1).escalate is True


def test_history_p90_tokens_escalates() -> None:
    history = _samples(
        "implement", 5, tokens=30_000, status="success"
    )
    decision = should_escalate(
        {"role": "implement", "write_scope": ["app/a.py"]},
        attempt=1,
        history=history,
        task_type="orchestrated_implement",
        min_samples=5,
    )
    assert decision.escalate is True
    assert decision.reason.startswith("history-p90-tokens")


def test_history_below_threshold_stays() -> None:
    history = _samples(
        "implement", 5, tokens=1_000, status="success"
    )
    decision = should_escalate(
        {"role": "implement", "write_scope": ["app/a.py"]},
        attempt=1,
        history=history,
        task_type="orchestrated_implement",
        min_samples=5,
    )
    assert decision.escalate is False


def test_history_failure_rate_escalates() -> None:
    history = _samples("review", 3, tokens=1_000, status="success")
    history += _samples("review", 2, tokens=1_000, status="failed")
    decision = should_escalate(
        {"role": "review"},
        attempt=1,
        history=history,
        task_type="orchestrated_implement",
        min_samples=5,
    )
    assert decision.escalate is True
    assert decision.reason.startswith("history-failure-rate")


def test_non_escalatable_role_ignores_history() -> None:
    history = _samples("document", 5, tokens=1_000_000, status="success")
    decision = should_escalate(
        {"role": "document"},
        attempt=1,
        history=history,
        min_samples=5,
    )
    assert decision.escalate is False
