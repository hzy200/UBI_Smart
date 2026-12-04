"""Phase 3D：runtime 的 steering API、事件翻译与暂停契约。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import AIMessage
from langgraph.types import Command

from ubismart.audit import AuditLogger, read_records
from ubismart.config import Settings
from ubismart.events import (
    PlanRevised,
    RunFailed,
    RunFinished,
    SteeringApplied,
    StepStarted,
    WorkflowRevised,
)
from ubismart.runtime import AgentRuntime

THREAD = "t-steering"


class _NullMemory:
    """内存桩：load/search 均返回空，避免真实内存层干扰用例。"""

    def load(self) -> list[str]:
        """返回空的历史片段。"""
        return []

    def search(self, query: str = "", limit: int = 8) -> list[str]:
        """返回空的检索结果。"""
        return []


class FakeGraph:
    """按脚本回放 `(mode, data)` 帧的假图，同时记录每次 astream 的入参。"""

    def __init__(self, script: list[tuple[str, Any]]) -> None:
        """保存回放脚本并初始化 astream 入参记录列表。"""
        self.script = script
        self.payloads: list[Any] = []

    async def astream(self, payload, config=None, stream_mode=None, subgraphs=None):  # noqa: ANN001
        """记录本次 payload 后按脚本逐帧产出 `(mode, data)`。"""
        self.payloads.append(payload)
        for mode, data in self.script:
            yield mode, data


def _updates(**kwargs: Any) -> tuple[str, dict]:
    """构造 `("updates", kwargs)` 帧，模拟图节点产出的更新事件。"""
    return ("updates", kwargs)


def _runtime(tmp_path, **overrides) -> AgentRuntime:
    """构建注入空内存的 AgentRuntime，便于各用例复用同一初始化路径。"""
    settings = Settings(_env_file=None, audit_dir=str(tmp_path), **overrides)
    runtime = AgentRuntime(
        settings, workspace="/mnt/d/proj", audit=AuditLogger(tmp_path)
    )
    runtime._memory = _NullMemory()  # type: ignore[assignment]
    return runtime


def _collect(runtime: AgentRuntime) -> list[Any]:
    """同步收集固定线程下 runtime.run 产生的全部事件。"""
    return asyncio.run(_collect_async(runtime))


async def _collect_async(runtime: AgentRuntime) -> list[Any]:
    """异步遍历 runtime.run 并收集事件到列表。"""
    return [event async for event in runtime.run("做事", thread_id=THREAD)]


def test_steer_audits_and_queues_a_command(tmp_path) -> None:
    """`steer` 既写一条 steering 审计，又把命令放进该 thread 的队列。"""
    runtime = _runtime(tmp_path)

    runtime.steer(THREAD, "pause", source="test")

    records = read_records(runtime.audit_path)
    assert [record.kind for record in records] == ["steering"]
    assert records[0].source == "test"
    assert records[0].detail == "pause"
    queued = runtime.steering.peek(THREAD)
    assert len(queued) == 1
    assert queued[0].action == "pause"
    assert queued[0].source == "test"


def test_cancel_steering_kills_active_processes(
    tmp_path, monkeypatch
) -> None:
    """cancel 不能只等节点边界：同步工具要先被终止。"""
    runtime = _runtime(tmp_path)
    calls: list[int] = []
    monkeypatch.setattr(
        runtime._sandbox,
        "cancel_active",
        lambda: calls.append(1) or 0,
        raising=False,
    )

    runtime.steer(THREAD, "pause", source="test")
    assert calls == []
    runtime.steer(THREAD, "cancel", source="test")
    assert calls == [1]


def test_fresh_run_clears_stale_commands_but_keeps_early_new_ones(tmp_path) -> None:
    """清队列必须发生在耗时初始化之前。

    旧指令要在新 run 开始前作废；但用户在初始化期间（记忆读取、画像探测）
    提交的指令不能一起被清掉 —— 那正是 TUI/Web 上最早能点到按钮的窗口。
    """
    runtime = _runtime(tmp_path)
    runtime.steer(THREAD, "replan", source="test")  # 上一轮残留

    class _SubmittingMemory:
        """在初始化检索期间提交 /cancel 的内存桩。"""

        def load(self) -> list[str]:
            """返回空历史。"""
            return []

        def search(self, query: str = "", limit: int = 8) -> list[str]:
            """模拟初始化期间用户提交取消指令。"""
            # 模拟初始化过程中用户提交 /cancel
            runtime.steer(THREAD, "cancel", source="test")
            return []

    class _PeekGraph(FakeGraph):
        """记录图入口可见 steering 命令的假图。"""

        def __init__(self, script: list[tuple[str, Any]]) -> None:
            """初始化记录列表。"""
            super().__init__(script)
            self.seen: list[str] = []

        async def astream(  # type: ignore[override]
            self, payload, config=None, stream_mode=None, subgraphs=None
        ):
            """记录入口命令后回放父类脚本。"""
            self.seen = [
                command.action
                for command in runtime.steering.peek(THREAD)
            ]
            async for item in super().astream(
                payload, config, stream_mode, subgraphs
            ):
                yield item

    runtime._memory = _SubmittingMemory()  # type: ignore[assignment]
    graph = _PeekGraph(
        [_updates(respond={"messages": [AIMessage(content="完成")]})]
    )
    runtime._graph = graph

    _collect(runtime)

    # 启动前的 replan 被清掉；初始化期间提交的 cancel 保留到图入口。
    assert graph.seen == ["cancel"]


def test_steering_update_becomes_an_event_and_closes_the_step(tmp_path) -> None:
    """图返回的 steering_step 翻译成 SteeringApplied 事件，随后仍以 RunFinished 收尾。"""
    runtime = _runtime(tmp_path)
    runtime._graph = FakeGraph(
        [
            _updates(
                steering_step={
                    "steering_applied": [
                        {
                            "action": "add",
                            "task_id": "user-1",
                            "detail": "已追加只读任务",
                        }
                    ],
                    "steering_cancelled": True,
                }
            ),
            _updates(respond={"messages": [AIMessage(content="已取消")]}),
        ]
    )

    events = _collect(runtime)

    applied = [event for event in events if isinstance(event, SteeringApplied)]
    assert applied and applied[0].action == "add"
    assert applied[0].task_id == "user-1"
    assert isinstance(events[-1], RunFinished)


def test_add_steering_syncs_plan_for_the_next_step(tmp_path) -> None:
    """direct /add 后，事件层必须用新计划开下一步（文案与 total 都正确）。"""
    runtime = _runtime(tmp_path)
    runtime._graph = FakeGraph(
        [
            _updates(
                planner={
                    "plan": ["第一步", "第二步"],
                    "plan_kinds": ["implement", "implement"],
                    "plan_version": 3,
                }
            ),
            _updates(
                steering_step={
                    "plan": ["第一步", "第二步", "第三步"],
                    "plan_kinds": ["implement", "implement", "explore"],
                    "steering_applied": [
                        {
                            "action": "add",
                            "task_id": "",
                            "detail": "已追加计划步骤：第三步",
                        }
                    ],
                }
            ),
            _updates(advance={"step_idx": 2}),
            _updates(respond={"messages": [AIMessage(content="完成")]}),
        ]
    )

    events = _collect(runtime)

    revised = [event for event in events if isinstance(event, PlanRevised)]
    assert revised
    assert revised[-1].steps == ["第一步", "第二步", "第三步"]
    assert revised[-1].plan_version == 3
    started = [event for event in events if isinstance(event, StepStarted)]
    assert started[-1].index == 2
    assert started[-1].total == 3
    assert started[-1].text == "第三步"


def test_abort_marker_does_not_leak_into_the_next_run(tmp_path) -> None:
    """上一轮 /abort 后，下一轮 fresh run 的 inputs 必须把它清掉。"""
    runtime = _runtime(tmp_path)
    runtime._graph = FakeGraph(
        [
            _updates(
                steering_dispatch={
                    "steering_aborted": True,
                    "steering_cancelled": True,
                }
            ),
            _updates(respond={"messages": [AIMessage(content="已中止")]}),
        ]
    )
    _collect(runtime)

    second = FakeGraph(
        [_updates(respond={"messages": [AIMessage(content="新任务")]})]
    )
    runtime._graph = second
    _collect(runtime)

    assert second.payloads[0]["steering_aborted"] is False


def test_workflow_revised_is_emitted_after_task_graph_created(tmp_path) -> None:
    """任务图重建时发出 WorkflowRevised，带上原因与新任务列表。"""
    runtime = _runtime(tmp_path)
    runtime._graph = FakeGraph(
        [
            _updates(
                plan_tasks={
                    "tasks": [{"id": "r1-t1", "role": "explore", "goal": "剩余"}],
                    "workflow_revised_reason": "用户要求重规划",
                }
            ),
            _updates(respond={"messages": [AIMessage(content="好了")]}),
        ]
    )

    events = _collect(runtime)

    revised = [event for event in events if isinstance(event, WorkflowRevised)]
    assert revised and revised[0].reason == "用户要求重规划"
    assert revised[0].tasks[0]["id"] == "r1-t1"


def test_steering_pause_interrupt_ends_the_stream_without_run_finished(
    tmp_path,
) -> None:
    """暂停中断会结束事件流但不发 RunFinished：run 尚未完成，等待 resume。"""
    runtime = _runtime(tmp_path)
    runtime._graph = FakeGraph(
        [
            (
                "updates",
                {
                    "__interrupt__": [
                        SimpleNamespace(
                            value={
                                "steering": "pause",
                                "message": "运行已暂停；/resume 继续",
                            }
                        )
                    ]
                },
            )
        ]
    )

    events = _collect(runtime)

    applied = [event for event in events if isinstance(event, SteeringApplied)]
    assert applied and applied[0].action == "pause"
    assert applied[0].detail.startswith("运行已暂停")
    assert not any(isinstance(event, RunFinished) for event in events)


def test_resume_steering_sends_the_resume_payload(tmp_path) -> None:
    """恢复用 Command 携带 resume 负载继续图执行，收尾清掉暂停标记。"""
    runtime = _runtime(tmp_path)
    graph = FakeGraph(
        [_updates(respond={"messages": [AIMessage(content="继续完成")]})]
    )
    runtime._graph = graph
    runtime.steering.mark_paused(THREAD)

    async def collect() -> list[Any]:
        """收集恢复流程产生的全部事件。"""
        return [event async for event in runtime.resume_steering(THREAD)]

    events = asyncio.run(collect())

    assert isinstance(events[0], SteeringApplied)
    assert events[0].action == "resume"
    assert isinstance(graph.payloads[0], Command)
    assert graph.payloads[0].resume == {"steering": "resume"}
    assert isinstance(events[-1], RunFinished)
    # 收尾会清掉暂停标记
    assert runtime.is_paused(THREAD) is False


def test_resume_steering_respects_the_resume_limit(tmp_path) -> None:
    """达到恢复次数上限后不再恢复，直接以 RunFailed 说明超限。"""
    runtime = _runtime(tmp_path, max_resumes=1)
    runtime.steering.mark_paused(THREAD)
    runtime._resume_counts[THREAD] = 1

    async def collect() -> list[Any]:
        """收集超限恢复流程产生的全部事件。"""
        return [event async for event in runtime.resume_steering(THREAD)]

    events = asyncio.run(collect())

    assert isinstance(events[-1], RunFailed)
    assert "上限" in events[-1].message
