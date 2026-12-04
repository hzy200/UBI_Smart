"""评测 trace 的紧凑化与聚合（RFC-0013 P0）。

只测纯函数，不需要 WSL、模型或评测工作区。
"""

from __future__ import annotations

import sys
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parents[1] / "eval"
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

from harness import (  # noqa: E402
    TaskResult,
    mechanism_summary,
    task_graph_of,
    worker_outcome_of,
)

from ubismart.events import WorkerFinished  # noqa: E402


def test_task_graph_of_compacts_tasks() -> None:
    """把运行态任务图压成评测用摘要：统计边/阶段，任务只留关键字段。"""
    state = {
        "tasks": [
            {
                "id": "t1",
                "role": "explore",
                "stage": 0,
                "depends_on": [],
                "write_scope": [],
                "acceptance_refs": [0],
            },
            {
                "id": "t2",
                "role": "implement",
                "stage": 1,
                "depends_on": ["t1"],
                "write_scope": ["src/a.py"],
                "acceptance_refs": [0, 1],
            },
        ],
        "task_status": {"t1": "success", "t2": "failed"},
        "task_attempts": {"t1": 1, "t2": 2},
        "orchestrator_degraded": True,
    }

    graph = task_graph_of(state)

    assert graph["edges"] == 1
    assert graph["stages"] == [0, 1]
    assert graph["degraded"] is True
    assert graph["tasks"][0] == {
        "id": "t1",
        "role": "explore",
        "stage": 0,
        "depends_on": [],
        "status": "success",
        "attempts": 1,
        "write_scope": 0,
        "acceptance_refs": 1,
    }
    assert graph["tasks"][1]["status"] == "failed"
    assert graph["tasks"][1]["attempts"] == 2
    assert graph["tasks"][1]["write_scope"] == 1


def test_task_graph_of_tolerates_missing_state() -> None:
    """空状态不报错，返回空图骨架。"""
    assert task_graph_of({}) == {
        "tasks": [],
        "edges": 0,
        "stages": [],
        "degraded": False,
    }


def test_worker_outcome_is_bounded() -> None:
    """worker 结果摘要与错误被截断、越界清单被限长，避免 trace 膨胀。"""
    event = WorkerFinished(
        task_id="t1",
        role="test",
        status="failed",
        attempt=2,
        timed_out=True,
        summary="x" * 1_000,
        merge_error="e" * 1_000,
        scope_violations=["a.py", "b.py", "c.py", "d.py", "e.py", "f.py"],
    )

    outcome = worker_outcome_of(event)

    assert outcome["status"] == "failed"
    assert outcome["attempt"] == 2
    assert outcome["timed_out"] is True
    assert len(outcome["summary"]) <= 300
    assert len(outcome["merge_error"]) <= 300
    assert outcome["scope_violations"] == ["a.py", "b.py", "c.py", "d.py", "e.py"]


def test_mechanism_summary_reports_scenarios_and_timeouts() -> None:
    """机制汇总统计场景分布、worker 超时数与发生越界的任务数。"""
    results = [
        TaskResult(
            task_id="x",
            category="cross_file",
            verdict="passed",
            tier="long",
            scenario="enterprise",
            worker_statuses={"failed": 1},
            worker_outcomes=[
                {"task_id": "t1", "timed_out": True, "scope_violations": []}
            ],
        ),
        TaskResult(
            task_id="y",
            category="spec",
            verdict="failed",
            tier="long",
            scenario="enterprise",
            worker_outcomes=[
                {"task_id": "t2", "timed_out": False, "scope_violations": ["a.py"]}
            ],
        ),
    ]

    mechanism = mechanism_summary(results)

    assert mechanism["scenarios"] == {"enterprise": 2}
    assert mechanism["worker_timeouts"] == 1
    assert mechanism["tasks_with_worker_scope_violations"] == 1
