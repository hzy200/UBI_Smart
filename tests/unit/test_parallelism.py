"""并行收益预估：去重、宽度与收益比。"""

from __future__ import annotations

from typing import Any

from ubismart.orchestrator.parallelism import (
    dedupe_readonly_tasks,
    parallel_stats,
    worth_parallelizing,
)


def _task(
    task_id: str,
    *,
    role: str = "explore",
    goal: str = "定位",
    inputs: list[str] | None = None,
    deps: list[str] | None = None,
    stage: int = 0,
) -> dict[str, Any]:
    """构造一个任务字典，支持角色、输入、依赖与阶段。"""
    return {
        "id": task_id,
        "role": role,
        "goal": goal,
        "inputs": inputs or [],
        "depends_on": deps or [],
        "stage": stage,
    }


def test_identical_readonly_tasks_are_deduped() -> None:
    """只读任务的去重按规范化后的输入路径判断（`a.py` 与 `./a.py` 视为同一）。"""
    tasks, dropped = dedupe_readonly_tasks(
        [
            _task("t1", inputs=["a.py"]),
            _task("t2", inputs=["./a.py"]),
            _task("t3", inputs=["b.py"]),
        ]
    )

    assert [task["id"] for task in tasks] == ["t1", "t3"]
    assert dropped == ["t2"]


def test_duplicate_with_dependents_is_kept() -> None:
    """被其他任务依赖的重复任务不能删：删掉会让下游失去依赖目标。"""
    tasks, dropped = dedupe_readonly_tasks(
        [
            _task("t1"),
            _task("t2"),
            _task("t3", role="review", deps=["t2"]),
        ]
    )

    assert [task["id"] for task in tasks] == ["t1", "t2", "t3"]
    assert dropped == []


def test_implement_tasks_are_never_deduped() -> None:
    """写任务哪怕输入相同也各自保留：合并它们的副作用无法等价。"""
    tasks, dropped = dedupe_readonly_tasks(
        [
            _task("i1", role="implement", inputs=["src/"]),
            _task("i2", role="implement", inputs=["./src/"]),
        ]
    )

    assert len(tasks) == 2
    assert dropped == []


def test_parallel_stats_reports_width_and_gain() -> None:
    """统计给出任务数、并发宽度、关键路径与收益比，作为是否并行的依据。"""
    stats = parallel_stats(
        [
            _task("t1"),
            _task("t2"),
            _task("t3", deps=["t1"]),
        ]
    )

    assert stats["task_count"] == 3
    assert stats["width"] == 2
    assert stats["critical_path"] == 2
    assert stats["gain"] == 1.5


def test_serial_chain_is_not_worth_parallelizing() -> None:
    """纯串行链收益比为 1.0，低于阈值不该并行；阈值设为 0 时则总视为值得。"""
    chain = [_task("t1"), _task("t2", deps=["t1"])]

    assert parallel_stats(chain)["gain"] == 1.0
    assert not worth_parallelizing(chain, 1.2)
    assert worth_parallelizing(chain, 0)


def test_independent_tasks_are_worth_parallelizing() -> None:
    """两个互相独立的任务收益比为 2.0，超过阈值应判为值得并行。"""
    independent = [_task("t1"), _task("t2")]

    assert parallel_stats(independent)["gain"] == 2.0
    assert worth_parallelizing(independent, 1.2)
