"""scheduler 抽出的调度策略：限流、token 预算、合并队列。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ubismart.orchestrator import merge_queue as merge_queue_module
from ubismart.orchestrator.merge_queue import MergeQueue
from ubismart.orchestrator.scheduling import (
    RateLimitState,
    TokenBudget,
    aged_priority,
    ewma_usage,
    is_retryable,
    task_priority,
    task_token_reserve,
)


def test_rate_limit_state_backs_off_and_recovers() -> None:
    """遇到 429 指数退避、并发减半（下限 1）；一次成功即恢复并发并清冷却。"""
    state = RateLimitState(max_limit=3, backoff_base=0.5)
    limited = {"status": "failed", "summary": "429 Too Many Requests"}

    delay = state.on_result(limited, now=100.0)

    assert delay == 0.5
    assert state.current_limit == 2
    assert state.not_before == 100.5
    assert state.wait_remaining(now=100.1) == pytest.approx(0.4)

    second = state.on_result(limited, now=100.5)
    assert second == 1.0
    assert state.current_limit == 1
    # 退避时长翻倍，但并发下限是 1。
    assert state.on_result(limited, now=101.5) == 2.0
    assert state.current_limit == 1

    assert state.on_result({"status": "success"}, now=104.0) is None
    assert state.current_limit == 2


def test_global_wait_extends_the_cooldown() -> None:
    """全局等待会把 not_before 推迟到该时刻，之前不可启动。"""
    state = RateLimitState(max_limit=2, backoff_base=0.1)

    state.note_global_wait(2.0, now=10.0)

    assert state.not_before == 12.0
    assert state.can_launch(now=11.9) is False
    assert state.can_launch(now=12.0) is True


def test_rate_limit_state_survives_a_checkpoint_boundary() -> None:
    """scheduler 每次回到节点都会重建状态，学到的东西必须随 state 回来。"""
    limited = {"status": "failed", "summary": "429 Too Many Requests"}
    state = RateLimitState(max_limit=4, backoff_base=0.5)
    state.on_result(limited)
    state.on_result(limited)

    restored = RateLimitState(max_limit=4, backoff_base=0.5)
    restored.restore(state.snapshot())

    assert restored.current_limit == 2
    assert restored.streak == 2
    assert restored.wait_remaining() > 0


def test_rate_limit_restore_clamps_bad_values() -> None:
    """恢复快照时对越界/非法字段做钳制，避免坏数据把限流器带崩。"""
    state = RateLimitState(max_limit=3, backoff_base=0.5)

    state.restore({"current_limit": 99, "streak": -1, "not_before_wall": "bad"})

    assert state.current_limit == 3
    assert state.streak == 0
    assert state.wait_remaining() == 0


def test_token_budget_reserves_then_settles_actual_usage() -> None:
    """预扣占位、结算按实际用量回填；超出上限的预扣被拒绝。"""
    budget = TokenBudget(100, [{"input_tokens": 40, "output_tokens": 0}])

    assert budget.spent == 40
    assert budget.reserve("t1", 60) is True
    assert budget.reserved == 60
    # 40 + 60 + 1 超过上限。
    assert budget.reserve("t2", 1) is False

    budget.settle("t1", {"input_tokens": 10, "output_tokens": 5})
    assert budget.reserved == 0
    assert budget.spent == 55
    assert budget.reserve("t2", 45) is True


def test_unlimited_token_budget_still_tracks_spending() -> None:
    """上限为 0 表示不限制，但仍然累计实际花费用于统计。"""
    budget = TokenBudget(0)

    assert budget.reserve("t1", 999_999) is True
    budget.settle("t1", {"input_tokens": 10, "output_tokens": 1})
    assert budget.spent == 11
    assert budget.enabled is False


def test_aging_raises_priority_but_does_not_beat_implement() -> None:
    """等待越久优先级越高（封顶 +20），但仍不越过 implement 的基础优先级。"""
    assert aged_priority(10, 0) == 10
    assert aged_priority(10, 25) == 12
    assert aged_priority(10, 1000) == 30  # 封顶 +20
    # aging 后仍低于 implement 的基础优先级 30（同级封顶）。
    assert aged_priority(10, 1000) <= 30


def test_task_priority_and_reserve_can_be_overridden() -> None:
    """任务级 priority/max_tokens 覆盖角色默认；非法值回退到默认。"""
    assert task_priority({"role": "implement"}) == 30
    assert task_priority({"role": "implement", "priority": 99}) == 99
    assert task_priority({"role": "implement", "priority": "bad"}) == 30
    assert task_token_reserve({"role": "explore"}) == 2_000
    assert task_token_reserve({"role": "explore", "max_tokens": 123}) == 123


def test_ewma_usage_weights_recent_results_and_filters_role() -> None:
    """EWMA 对最近结果加权，并只统计指定角色；无该角色返回 0。"""
    results = [
        {
            "role": "explore",
            "status": "success",
            "input_tokens": 1_000,
            "output_tokens": 0,
        },
        {
            "role": "explore",
            "status": "success",
            "input_tokens": 4_000,
            "output_tokens": 1_000,
        },
        {
            "role": "implement",
            "status": "success",
            "input_tokens": 99_999,
            "output_tokens": 0,
        },
    ]

    # 1000 → 0.3 * 5000 + 0.7 * 1000 = 2200，不受其它角色影响。
    assert ewma_usage(results, "explore") == 2_200
    assert ewma_usage(results, "review") == 0


def test_ewma_ignores_failed_and_stale_attempts() -> None:
    """失败样本与过时的旧 attempt 不参与 EWMA，只取每个任务最新成功结果。"""
    results = [
        {
            "task_id": "a",
            "attempt": 1,
            "role": "explore",
            "status": "failed",
            "input_tokens": 100,
            "output_tokens": 0,
        },
        {
            "task_id": "a",
            "attempt": 2,
            "role": "explore",
            "status": "success",
            "input_tokens": 1_000,
            "output_tokens": 0,
        },
        {
            "task_id": "b",
            "attempt": 1,
            "role": "explore",
            "status": "success",
            "input_tokens": 3_000,
            "output_tokens": 0,
        },
    ]

    # 失败样本 100 被丢弃；a 只取 attempt=2 的 1000。
    # 1000 → 0.3 * 3000 + 0.7 * 1000 = 1600。
    assert ewma_usage(results, "explore") == 1_600


def test_is_retryable_separates_deterministic_failures() -> None:
    """瞬时异常可重试；缺少 write_scope、工作区脏等确定性失败不应重试。"""
    assert is_retryable(
        {"status": "failed", "summary": "worker 异常：TimeoutError"}
    )
    assert not is_retryable(
        {
            "status": "failed",
            "summary": "implement 任务没有 write_scope，拒绝执行",
        }
    )
    assert not is_retryable(
        {
            "status": "failed",
            "error": "工作区有未提交改动，写 worker 已禁用",
        }
    )


def test_merge_queue_discard_reports_cancelled() -> None:
    """丢弃合并队列时，待合并项以 cancelled、未合并的状态回执。"""
    queue = MergeQueue()
    finalized: list[dict[str, Any]] = []
    queue.add({"task_id": "t1", "status": "success"})

    queue.discard("用户取消", finalized.append)

    assert not queue
    assert finalized[0]["status"] == "cancelled"
    assert finalized[0]["merged"] is False


def test_merge_queue_only_waits_for_in_flight_implement_workers() -> None:
    """只有真正在飞的 implement worker 才阻塞 flush，待启动/待合并都不算。"""
    queue = MergeQueue()
    by_id = {"i1": {"role": "implement"}, "i2": {"role": "implement"}}
    status = {"i1": "success", "i2": "pending"}

    # 只有真正在跑的 implement 才阻止 flush；待启动的（可能正被合并背压）
    # 和已完成待合并的都不算。
    assert queue.has_active_implement(
        in_flight={"i1"}, status=status, by_id=by_id
    )
    assert not queue.has_active_implement(
        in_flight=set(), status=status, by_id=by_id
    )


def test_take_mergeable_selects_disjoint_components() -> None:
    """按路径连通分量选取可合并任务：共享文件的整组取出，与在飞冲突的留下。"""
    queue = MergeQueue()
    for task_id in ("i1", "i2", "i3"):
        queue.add({"task_id": task_id, "status": "success"})

    selected = queue.take_mergeable(
        blocked_paths={"b.py"},
        paths_by_task={
            "i1": ["a.py"],
            "i2": ["b.py"],
            "i3": ["a.py"],
        },
    )

    # i1 与 i3 共享 a.py，必须整组选中；i2 与在飞任务冲突，留下。
    assert {record["task_id"] for record in selected} == {"i1", "i3"}
    assert [record["task_id"] for record in queue.pending] == ["i2"]


def test_take_next_mergeable_group_returns_one_component_at_a_time() -> None:
    """每轮只取一个可合并分量，剩下的留到下一次。"""
    queue = MergeQueue()
    for task_id in ("i1", "i2", "i3"):
        queue.add({"task_id": task_id, "status": "success"})
    paths = {"i1": ["a.py"], "i2": ["b.py"], "i3": ["a.py"]}

    first = queue.take_next_mergeable_group(
        blocked_paths=set(), paths_by_task=paths
    )
    # i1/i3 共享 a.py，必须整组取出；i2 留给下一轮。
    assert {record["task_id"] for record in first} == {"i1", "i3"}
    assert [record["task_id"] for record in queue.pending] == ["i2"]

    second = queue.take_next_mergeable_group(
        blocked_paths=set(), paths_by_task=paths
    )
    assert [record["task_id"] for record in second] == ["i2"]
    assert queue.pending == []


def test_take_mergeable_falls_back_when_paths_are_unknown() -> None:
    """有任务路径未知时不做冒险选择，本轮不取、全部留待下轮。"""
    queue = MergeQueue()
    queue.add({"task_id": "i1", "status": "success"})
    queue.add({"task_id": "i2", "status": "success"})

    selected = queue.take_mergeable(
        blocked_paths=set(),
        paths_by_task={"i1": ["a.py"]},
    )

    assert selected == []
    assert [record["task_id"] for record in queue.pending] == ["i1", "i2"]


def test_take_mergeable_ignores_stale_cache_entries() -> None:
    """路径缓存里已合并任务的残留项不参与分量计算。"""
    queue = MergeQueue()
    queue.add({"task_id": "i1", "status": "success"})

    # merge_paths 里可能残留已合并任务的路径；不能让它参与分量计算。
    selected = queue.take_mergeable(
        blocked_paths=set(),
        paths_by_task={
            "i1": ["a.py"],
            "already-merged": ["b.py"],
        },
    )

    assert [record["task_id"] for record in selected] == ["i1"]


def test_take_mergeable_treats_directory_scope_as_conflict() -> None:
    """在飞的目录级改动与子文件改动视为冲突，不能并行合并。"""
    queue = MergeQueue()
    queue.add({"task_id": "i1", "status": "success"})

    selected = queue.take_mergeable(
        blocked_paths={"app"},
        paths_by_task={"i1": ["app/x.py"]},
    )

    assert selected == []
    assert [record["task_id"] for record in queue.pending] == ["i1"]


def test_merge_queue_flush_marks_merged_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """flush 调用原子合并，并把每个任务标记为已合并、带上快照 id。"""

    async def fake_merge(sandbox, root, records, *, allow_overlap=False):  # noqa: ANN001
        """返回所有记录合并成功。"""
        return {
            record["task_id"]: (True, "", ["snap-1"]) for record in records
        }

    monkeypatch.setattr(
        merge_queue_module, "merge_implement_patches_atomic", fake_merge
    )
    queue = MergeQueue()
    finalized: list[dict[str, Any]] = []
    queue.add({"task_id": "i1", "status": "partial"})

    merged = asyncio.run(
        queue.flush(
            sandbox=object(),
            root="/ws",
            allow_overlap=False,
            finalize=finalized.append,
        )
    )

    assert merged is True
    assert finalized[0]["merged"] is True
    assert finalized[0]["snapshot_ids"] == ["snap-1"]
    assert not queue
