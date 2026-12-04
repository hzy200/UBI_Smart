"""runtime 对子智能体事件的翻译、token 累计与审计。

用脚本化假图回放 `(mode, data)`，不碰 LLM / 沙箱。
"""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage

from ubismart.audit import AuditLogger, read_records
from ubismart.config import Settings
from ubismart.events import RunFinished, SubAgentFinished, SubAgentStarted
from ubismart.runtime import AgentRuntime
from ubismart.tools.artifacts import CallArtifact, SubAgentArtifact, pack
from ubismart.tools.delegate import DELEGATE_EXPLORE

THREAD = "t-sub"


class _NullMemory:
    """空记忆实现，避免 runtime 触达真实存储。"""
    def load(self) -> list[str]:
        """返回空记忆列表。"""
        return []

    def search(self, query: str = "", limit: int = 8) -> list[str]:
        """返回空检索结果。"""
        return []


class FakeGraph:
    """脚本化假图，按顺序回放 (mode, data) 帧。"""
    def __init__(self, script: list[tuple[str, Any]]) -> None:
        """保存回放脚本。"""
        self.script = script

    async def astream(self, payload, config=None, stream_mode=None, subgraphs=None):  # noqa: ANN001
        """依次 yield 脚本里的模式与数据。"""
        for mode, data in self.script:
            yield mode, data


def _updates(**kwargs: Any) -> tuple[str, dict]:
    """构造一个 updates 模式的流式帧。"""
    return ("updates", kwargs)


def _runtime(tmp_path) -> AgentRuntime:
    """构造带假记忆与临时审计目录的 runtime。"""
    settings = Settings(_env_file=None, audit_dir=str(tmp_path))
    runtime = AgentRuntime(
        settings, workspace="/mnt/d/proj", audit=AuditLogger(tmp_path)
    )
    runtime._memory = _NullMemory()  # type: ignore[assignment]
    return runtime


def _artifact(
    call_id: str = "d1",
    *,
    goal: str = "找到入口",
    summary: str = "入口在 main.py",
    input_tokens: int = 300,
    output_tokens: int = 40,
) -> SubAgentArtifact:
    """构造子智能体成功产物，含 token 统计与工具调用。"""
    return SubAgentArtifact(
        agent_id=f"explore:{call_id}",
        parent_call_id=call_id,
        goal=goal,
        status="success",
        summary=summary,
        relevant_files=["main.py"],
        findings=["main() 在 main.py:3"],
        tool_calls=[
            {
                "call_id": f"child-{call_id}",
                "name": "file_read",
                "args": {"path": "main.py", "reason": "看入口"},
                "ok": True,
                "duration_ms": 7,
                "round": 1,
            }
        ],
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        duration_ms=1200,
    )


def _delegate_call(call_id: str = "d1", goal: str = "找到入口") -> AIMessage:
    """构造一次 delegate_explore 工具调用。"""
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": DELEGATE_EXPLORE,
                "args": {"goal": goal, "paths": [], "reason": "不熟"},
                "id": call_id,
            }
        ],
    )


def _delegate_result(
    artifact: SubAgentArtifact | None, *, call_id: str = "d1"
) -> ToolMessage:
    """构造子智能体结果消息；artifact 为 None 时模拟执行异常。"""
    if artifact is None:
        return ToolMessage(
            content="工具执行异常：RuntimeError: boom",
            tool_call_id=call_id,
            name=DELEGATE_EXPLORE,
            artifact=None,
        )
    return ToolMessage(
        content=pack("摘要", artifact),
        tool_call_id=artifact.parent_call_id or call_id,
        name=DELEGATE_EXPLORE,
        artifact=artifact.model_dump(),
    )


def _collect(runtime: AgentRuntime) -> list[Any]:
    """同步收集 run() 产出的全部事件。"""
    return asyncio.run(_collect_async(runtime))


async def _collect_async(runtime: AgentRuntime) -> list[Any]:
    """异步驱动 run() 并收集事件列表。"""
    return [event async for event in runtime.run("找入口", thread_id=THREAD)]


def test_subagent_events_are_paired_and_tokens_are_counted(tmp_path) -> None:
    """子智能体开始与结束事件按 call_id 配对，且 token 计入本轮总量。"""
    runtime = _runtime(tmp_path)
    runtime._graph = FakeGraph(
        [
            _updates(act={"messages": [_delegate_call()]}),
            _updates(tools={"messages": [_delegate_result(_artifact())]}),
            _updates(
                respond={
                    "messages": [
                        AIMessage(
                            content="完成",
                            usage_metadata={
                                "input_tokens": 50,
                                "output_tokens": 10,
                                "total_tokens": 60,
                            },
                        )
                    ]
                }
            ),
        ]
    )
    events = _collect(runtime)

    started = next(e for e in events if isinstance(e, SubAgentStarted))
    finished = next(e for e in events if isinstance(e, SubAgentFinished))
    assert (started.agent_id, started.parent_call_id) == ("d1", "d1")
    assert started.goal == "找到入口"
    assert (finished.agent_id, finished.status) == ("explore:d1", "success")
    assert finished.summary == "入口在 main.py"
    assert finished.relevant_files == ["main.py"]
    assert events.index(started) < events.index(finished)

    # 子智能体的 300/40 必须计入本轮总量
    run_end = next(e for e in events if isinstance(e, RunFinished))
    assert (run_end.input_tokens, run_end.output_tokens) == (350, 50)


def test_multiple_subagents_are_paired_by_call_id(tmp_path) -> None:
    """同一条 act 消息里的多个 delegate 并发执行后，事件仍按 call_id 配对。"""
    runtime = _runtime(tmp_path)
    call = AIMessage(
        content="",
        tool_calls=[
            {
                "name": DELEGATE_EXPLORE,
                "args": {"goal": "甲", "paths": [], "reason": "并发"},
                "id": "d0",
            },
            {
                "name": DELEGATE_EXPLORE,
                "args": {"goal": "乙", "paths": [], "reason": "并发"},
                "id": "d1",
            },
        ],
    )
    runtime._graph = FakeGraph(
        [
            _updates(act={"messages": [call]}),
            _updates(
                tools={
                    "messages": [
                        _delegate_result(
                            _artifact("d0", goal="甲", input_tokens=100, output_tokens=10)
                        ),
                        _delegate_result(
                            _artifact("d1", goal="乙", input_tokens=200, output_tokens=20)
                        ),
                    ]
                }
            ),
            _updates(
                respond={
                    "messages": [
                        AIMessage(
                            content="完成",
                            usage_metadata={
                                "input_tokens": 50,
                                "output_tokens": 10,
                                "total_tokens": 60,
                            },
                        )
                    ]
                }
            ),
        ]
    )
    events = _collect(runtime)

    started = [e for e in events if isinstance(e, SubAgentStarted)]
    finished = [e for e in events if isinstance(e, SubAgentFinished)]
    assert [e.agent_id for e in started] == ["d0", "d1"]
    assert [e.agent_id for e in finished] == ["explore:d0", "explore:d1"]
    assert [e.status for e in finished] == ["success", "success"]

    run_end = next(e for e in events if isinstance(e, RunFinished))
    assert (run_end.input_tokens, run_end.output_tokens) == (350, 40)


def test_rejected_delegate_is_not_reported_as_a_subagent_failure(tmp_path) -> None:
    """预算/审批拒绝是宿主没让它跑，不能混进 failed。"""
    runtime = _runtime(tmp_path)
    runtime._graph = FakeGraph(
        [
            _updates(act={"messages": [_delegate_call()]}),
            _updates(
                tools={
                    "messages": [
                        ToolMessage(
                            content="本任务最多委派 6 次探索，已达到上限",
                            tool_call_id="d1",
                            name=DELEGATE_EXPLORE,
                            artifact=CallArtifact(
                                tool=DELEGATE_EXPLORE,
                                ok=False,
                                rejected=True,
                                decision="rejected",
                            ).model_dump(),
                        )
                    ]
                }
            ),
        ]
    )
    events = _collect(runtime)

    finished = next(e for e in events if isinstance(e, SubAgentFinished))
    assert finished.status == "rejected"


def test_subagent_actions_are_audited_with_agent_id(tmp_path) -> None:
    """子智能体及其工具调用在审计里带 agent_id 与 parent_call_id。"""
    runtime = _runtime(tmp_path)
    runtime._graph = FakeGraph(
        [
            _updates(act={"messages": [_delegate_call()]}),
            _updates(tools={"messages": [_delegate_result(_artifact())]}),
        ]
    )
    _collect(runtime)

    records = read_records(runtime.audit_path)
    subagent = next(r for r in records if r.kind == "subagent")
    assert subagent.agent_id == "explore:d1"
    assert subagent.parent_call_id == "d1"
    assert subagent.task == "找到入口"
    assert subagent.ok is True
    assert (subagent.input_tokens, subagent.output_tokens) == (300, 40)

    child = next(r for r in records if r.kind == "tool_call" and r.agent_id)
    assert child.agent_id == "explore:d1"
    assert child.parent_call_id == "d1"
    assert child.tool == "file_read"
    assert child.args["path"] == "main.py"
    assert child.ok is True


def test_failed_subagent_still_finishes_the_started_event(tmp_path) -> None:
    """子智能体失败时仍发出配对的 finished 事件并带错误摘要。"""
    runtime = _runtime(tmp_path)
    runtime._graph = FakeGraph(
        [
            _updates(act={"messages": [_delegate_call()]}),
            _updates(tools={"messages": [_delegate_result(None)]}),
        ]
    )
    events = _collect(runtime)

    started = next(e for e in events if isinstance(e, SubAgentStarted))
    finished = next(e for e in events if isinstance(e, SubAgentFinished))
    assert started.agent_id == finished.agent_id == "d1"
    assert finished.status == "failed"
    assert "boom" in finished.summary
