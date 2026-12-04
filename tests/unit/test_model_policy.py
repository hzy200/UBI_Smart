"""按复杂度与历史选择 worker 模型层级。

验证 should_escalate 的升级判据：重试、多目录写域、顺序波次、无界分支，
以及基于历史样本的 P90 token 与失败率；不可升级角色忽略这些信号。
"""

from __future__ import annotations

from ubismart.orchestrator.model_policy import should_escalate


def _samples(role: str, count: int, *, tokens: int, status: str = "success"):
    """构造 count 条指定角色/状态/token 的历史样本。"""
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
    """重试（attempt≥2）一律升级，原因为 retry。"""
    decision = should_escalate({"role": "explore"}, attempt=2)
    assert decision.escalate is True
    assert decision.reason == "retry"


def test_simple_explore_stays_cheap() -> None:
    """简单的首轮 explore 不升级，保持低成本模型。"""
    decision = should_escalate({"role": "explore"}, attempt=1)
    assert decision.escalate is False


def test_multi_dir_sequential_implement_escalates() -> None:
    """跨目录写域 + 后续阶段（顺序波次）的 implement 任务升级，原因含两项。"""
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
    """单目录、首阶段的 implement 任务不升级。"""
    task = {
        "role": "implement",
        "write_scope": ["app/a.py"],
        "stage": 0,
    }
    assert should_escalate(task, attempt=1).escalate is False


def test_unbounded_implement_escalates() -> None:
    """无界分支（branching=unbounded）的 implement 任务升级。"""
    task = {
        "role": "implement",
        "write_scope": ["app/a.py"],
        "branching": "unbounded",
        "stage": 1,
    }
    assert should_escalate(task, attempt=1).escalate is True


def test_history_p90_tokens_escalates() -> None:
    """历史同类任务 P90 token 偏高时升级。"""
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
    """历史 token 低于阈值时不升级。"""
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
    """历史失败率偏高（2/5）时升级，原因为 history-failure-rate。"""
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
    """document 等不可升级角色，即使历史 token 极高也不升级。"""
    history = _samples("document", 5, tokens=1_000_000, status="success")
    decision = should_escalate(
        {"role": "document"},
        attempt=1,
        history=history,
        min_samples=5,
    )
    assert decision.escalate is False


def test_long_goal_and_many_acceptance_do_not_escalate_alone() -> None:
    """长 goal / 多 acceptance 只是描述性信号，不再单独触发升级。"""
    task = {
        "role": "implement",
        "write_scope": ["app/a.py"],
        "stage": 0,
        "goal": "长目标" * 200,
        "acceptance": ["a", "b", "c", "d"],
    }
    assert should_escalate(task, attempt=1).escalate is False


def test_default_min_samples_requires_ten_samples() -> None:
    """历史判据默认要 10 条样本，9 条高 token 不足以升级。"""
    nine = _samples("implement", 9, tokens=30_000, status="success")
    assert should_escalate(
        {"role": "implement", "write_scope": ["app/a.py"]},
        attempt=1,
        history=nine,
        task_type="orchestrated_implement",
    ).escalate is False

    ten = _samples("implement", 10, tokens=30_000, status="success")
    assert should_escalate(
        {"role": "implement", "write_scope": ["app/a.py"]},
        attempt=1,
        history=ten,
        task_type="orchestrated_implement",
    ).escalate is True
