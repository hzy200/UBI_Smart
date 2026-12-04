"""AgentRuntime 的事件翻译循环。

这是整个架构的中枢：把 LangGraph 的原始流翻成前端认识的领域事件。
TUI 测试用的是假 runtime，所以这一层此前几乎没被覆盖。

做法是注入一张**脚本化的假图**——不碰 LLM、不碰沙箱，
只喂给 runtime 与真实图结构一致的 `(mode, data)` 序列，
断言它翻译出来的事件与审计记录。
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langgraph.errors import GraphRecursionError
from langgraph.types import Command, Interrupt

from ubismart.agents.policy import RepoProfile
from ubismart.audit import AuditError, AuditLogger, read_records
from ubismart.config import Settings
from ubismart.events import (
    ApprovalRequested,
    AssistantToken,
    CardEvent,
    Event,
    FileChanged,
    PlanCreated,
    RepairStarted,
    RunFailed,
    RunFinished,
    RunStarted,
    SteeringApplied,
    StepFinished,
    StepStarted,
    ToolCallFinished,
    ToolCallStarted,
    Verification,
    WorkflowSelected,
)
from ubismart.runtime import AgentRuntime
from ubismart.scenarios import resolve_scenario
from ubismart.tools.artifacts import CallArtifact, FileArtifact, ShellArtifact

THREAD = "t-1"


class _NullMemory:
    """`run()` 开头会读 `.agent/memory.md`（走 WSL）。

    这些是**无沙箱**的单元测试：图已被 FakeGraph 顶替，记忆也一并屏蔽，
    否则在 Linux CI（无 wsl.exe）上会因读记忆文件而失败。
    """

    def load(self) -> list[str]:
        """返回空记忆列表，屏蔽对 WSL 记忆文件的读取。"""
        return []

    def search(self, query: str = "", limit: int = 8) -> list[str]:
        """返回空检索结果，屏蔽记忆检索。"""
        return []


def _no_wsl(runtime: AgentRuntime) -> AgentRuntime:
    """把 runtime 的记忆替换为空实现，避免无 WSL 环境读文件。"""
    runtime._memory = _NullMemory()  # type: ignore[assignment]
    return runtime


class FakeGraph:
    """按脚本回放 LangGraph 的流；可选在某个位置抛异常。"""

    def __init__(self, script: list[tuple[str, Any]], *, error: Exception | None = None):
        """保存脚本、可选注入异常与调用记录。"""
        self.script = script
        self.error = error
        self.payloads: list[Any] = []
        self.configs: list[dict] = []

    async def astream(self, payload, config=None, stream_mode=None, subgraphs=None):  # noqa: ANN001
        """按脚本回放流；遇到注入的异常对象时抛出。"""
        self.payloads.append(payload)
        self.configs.append(config or {})
        for chunk in self.script:
            data = chunk[-1]
            if self.error is not None and data is self.error:
                raise self.error
            yield chunk


def _token(text: str, node: str) -> tuple[str, tuple]:
    """构造 messages 模式下的 (AIMessageChunk, 元数据) 二元组。"""
    return ("messages", (AIMessageChunk(content=text), {"langgraph_node": node}))


def _updates(**kwargs) -> tuple[str, dict]:
    """构造 updates 模式的流片段。"""
    return ("updates", kwargs)


def _tool_call(name: str, args: dict, call_id: str) -> AIMessage:
    """构造带单个工具调用的 AIMessage。"""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _shell_result(call_id: str, *, ok: bool = True, rejected: bool = False,
                  decision: str = "auto") -> ToolMessage:
    """构造带 ShellArtifact 的工具结果 ToolMessage。"""
    artifact = ShellArtifact(
        command="ls", ok=ok, rejected=rejected, decision=decision,
        exit_code=0 if ok else 1, duration_ms=12, level=0, level_label="L0 只读",
    )
    return ToolMessage(
        content=f"ok={ok}", tool_call_id=call_id, name="shell_exec",
        artifact=artifact.model_dump(),
    )


def _runtime(tmp_path, script: list, *, error: Exception | None = None, **overrides):
    """构造注入假图与空记忆的 runtime，绕开建图。"""
    settings = Settings(_env_file=None, audit_dir=str(tmp_path), **overrides)
    runtime = AgentRuntime(
        settings, workspace="/mnt/d/proj", audit=AuditLogger(tmp_path)
    )
    graph = FakeGraph(script, error=error)
    runtime._graph = graph  # 绕开建图（建图需要 API Key）
    return _no_wsl(runtime), graph


async def _collect(runtime: AgentRuntime, prompt: str = "干活") -> list[Event]:
    """收集一次全新 run 产出的全部事件。"""
    return [event async for event in runtime.run(prompt, thread_id=THREAD)]


async def _collect_resume(runtime: AgentRuntime, decisions: dict[str, bool]) -> list[Event]:
    """收集一次 resume 产出的全部事件。"""
    return [event async for event in runtime.resume(THREAD, decisions)]


def _run(coro) -> Any:
    """用 asyncio.run 同步执行协程并返回结果。"""
    return asyncio.run(coro)


def _kinds(events: list[Event]) -> list[str]:
    # 卡片是通知面的叠加层，不改变原有领域事件的顺序；序列断言忽略它。
    """提取事件类型序列，忽略通知卡片。"""
    return [e.type for e in events if e.type != "card"]


# ---------------- 完整一轮 ----------------

def test_full_run_event_sequence(tmp_path) -> None:
    """完整一轮（规划→act→工具→验证→收尾）产出的事件顺序与配对。"""
    script = [
        _updates(planner={"plan": ["看目录", "改文件"]}),
        ("messages", (AIMessageChunk(content="先看看"), {"langgraph_node": "act"})),
        _updates(act={"messages": [_tool_call("shell_exec", {"command": "ls"}, "c1")]}),
        _updates(tools={"messages": [_shell_result("c1")]}),
        ("messages", (AIMessageChunk(content="目录是空的"), {"langgraph_node": "act"})),
        _updates(act={"messages": [AIMessage(content="目录是空的")]}),
        _updates(verify={"verification": {
            "status": "ok", "command": "pytest", "summary": "1 passed",
        }}),
        _updates(advance={"step_idx": 1}),
        ("messages", (AIMessageChunk(content="最终结论"), {"langgraph_node": "respond"})),
        _updates(respond={"messages": [AIMessage(content="最终结论")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    assert _kinds(events) == [
        "run_started",
        "plan_created",
        "step_started",
        "assistant_token",
        "tool_call_started",
        "tool_call_finished",
        "assistant_token",
        "step_finished",
        "verification",
        "step_started",
        "assistant_token",
        # 第 2 步开了头却直接收尾（真实图里由 replan 砍掉剩余步骤触发），
        # 收尾前必须补一个 step_finished —— 否则前端进度条永远停在「进行中」
        "step_finished",
        "cost_report",
        "run_finished",
    ]


def test_run_finished_carries_the_final_answer(tmp_path) -> None:
    """RunFinished 带上 respond 产出的完整答复与 thread_id。"""
    script = [
        ("messages", (AIMessageChunk(content="答案"), {"langgraph_node": "respond"})),
        _updates(respond={"messages": [AIMessage(content="完整答案")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    finished = events[-1]
    assert isinstance(finished, RunFinished)
    assert finished.answer == "完整答案"
    assert finished.thread_id == THREAD


def test_answer_falls_back_to_streamed_tokens(tmp_path) -> None:
    """respond 没产出完整消息时，用流式攒下来的 token 兜底。"""
    script = [
        ("messages", (AIMessageChunk(content="流式"), {"langgraph_node": "respond"})),
        ("messages", (AIMessageChunk(content="答案"), {"langgraph_node": "respond"})),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))
    assert events[-1].answer == "流式答案"


def test_planner_emits_plan_then_first_step(tmp_path) -> None:
    """planner 更新同时发出计划与第一步 StepStarted。"""
    runtime, _ = _runtime(
        tmp_path,
        [
            _updates(
                planner={
                    "plan": ["甲", "乙"],
                    "plan_kinds": ["explore", "implement"],
                }
            )
        ],
    )
    events = _run(_collect(runtime))

    plan = next(e for e in events if isinstance(e, PlanCreated))
    started = next(e for e in events if isinstance(e, StepStarted))
    assert plan.steps == ["甲", "乙"]
    assert plan.kinds == ["explore", "implement"]
    assert (started.index, started.total, started.text) == (0, 2, "甲")


def test_advance_emits_step_with_plan_text(tmp_path) -> None:
    """advance 推进时用计划文案构造下一步 StepStarted。"""
    script = [_updates(planner={"plan": ["甲", "乙"]}), _updates(advance={"step_idx": 1})]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    steps = [e for e in events if isinstance(e, StepStarted)]
    assert (steps[-1].index, steps[-1].total, steps[-1].text) == (1, 2, "乙")


def test_only_act_and_respond_tokens_are_forwarded(tmp_path) -> None:
    """planner 的结构化调用不该被当成给用户看的文本流出去。"""
    script = [
        ("messages", (AIMessageChunk(content="内部推理"), {"langgraph_node": "planner"})),
        ("messages", (AIMessageChunk(content="给用户看"), {"langgraph_node": "act"})),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    texts = [e.text for e in events if isinstance(e, AssistantToken)]
    assert texts == ["给用户看"]


def test_empty_token_chunks_are_skipped(tmp_path) -> None:
    """空 token 分片不转发，避免前端收到空帧。"""
    script = [
        ("messages", (AIMessageChunk(content=""), {"langgraph_node": "act"})),
        ("messages", (AIMessageChunk(content="有内容"), {"langgraph_node": "act"})),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))
    assert [e.text for e in events if isinstance(e, AssistantToken)] == ["有内容"]


# ---------------- 工具调用 ----------------

def test_tool_call_started_is_annotated_with_level(tmp_path) -> None:
    """工具开始事件按命令分级标注 level 与 summary。"""
    script = [_updates(act={"messages": [
        _tool_call("shell_exec", {"command": "git commit -m x"}, "c1")
    ]})]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    started = next(e for e in events if isinstance(e, ToolCallStarted))
    assert started.call_id == "c1"
    assert started.level == "L2 变更性"
    assert started.summary == "git commit -m x"


def test_tool_pairing_uses_call_id_not_order(tmp_path) -> None:
    """同一轮可能有多个并行调用，只能靠 call_id 配对。"""
    script = [
        _updates(act={"messages": [
            _tool_call("shell_exec", {"command": "ls"}, "id-1"),
            _tool_call("shell_exec", {"command": "pwd"}, "id-2"),
        ]}),
        _updates(tools={"messages": [_shell_result("id-2"), _shell_result("id-1")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    finished = [e for e in events if isinstance(e, ToolCallFinished)]
    assert [e.call_id for e in finished] == ["id-2", "id-1"]


def test_denied_tool_call_is_marked(tmp_path) -> None:
    """被拒绝的工具调用在完成事件里标记 rejected 与 decision。"""
    script = [
        _updates(act={"messages": [_tool_call("shell_exec", {"command": "rm -rf /"}, "c1")]}),
        _updates(tools={"messages": [_shell_result("c1", ok=False, rejected=True,
                                                   decision="denied")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    finished = next(e for e in events if isinstance(e, ToolCallFinished))
    assert finished.rejected is True
    assert finished.decision == "denied"


def test_denied_non_file_tool_keeps_its_own_level(tmp_path) -> None:
    """git_commit / deps_install / run_tests 被拒时，level 应是工具自身的等级。

    早先这些调用一律产出 FileArtifact，事件层于是把它们标成「文件工具」，
    审计里的 level 也跟着错。
    """
    script = [
        _updates(act={"messages": [_tool_call("git_commit", {"message": "x"}, "c1")]}),
        _updates(tools={"messages": [ToolMessage(
            content="用户拒绝了这条命令",
            tool_call_id="c1",
            name="git_commit",
            artifact=CallArtifact(
                tool="git_commit", ok=False, rejected=True, decision="denied",
                level=2, level_label="L2 变更性",
            ).model_dump(),
        )]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    finished = next(e for e in events if isinstance(e, ToolCallFinished))
    assert finished.level == "L2 变更性"
    assert finished.rejected is True
    assert not [e for e in events if isinstance(e, FileChanged)]


def test_run_started_opens_the_stream_but_resume_does_not(tmp_path) -> None:
    """事件流的起点标记只属于全新 run；resume 是同一次运行的延续，不重复发。"""
    script = [_updates(respond={"messages": [AIMessage(content="好了")]})]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    assert isinstance(events[0], RunStarted)
    assert len([e for e in events if isinstance(e, RunStarted)]) == 1

    runtime._graph = FakeGraph([_updates(respond={"messages": [AIMessage(content="继续")]})])
    resumed = _run(_collect_resume(runtime, {}))
    assert not [e for e in resumed if isinstance(e, RunStarted)]


def test_file_change_is_emitted_only_for_mutations(tmp_path) -> None:
    """只有变更类文件操作发 FileChanged，只读操作不发。"""
    def _file_msg(action: str) -> ToolMessage:
        """构造指定 action 的文件操作结果消息。"""
        artifact = FileArtifact(path="a.py", action=action, ok=True, added=1, removed=1,
                                diff="--- a\n+++ b\n", snapshot_id="s1")
        return ToolMessage(content="x", tool_call_id="c1", name="file_edit",
                           artifact=artifact.model_dump())

    script = [
        _updates(act={"messages": [_tool_call("file_read", {"path": "a.py"}, "c1")]}),
        _updates(tools={"messages": [_file_msg("read")]}),
        _updates(act={"messages": [_tool_call("file_edit", {"path": "a.py"}, "c2")]}),
        _updates(tools={"messages": [_file_msg("edit")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    changes = [e for e in events if isinstance(e, FileChanged)]
    assert len(changes) == 1
    assert changes[0].path == "a.py"
    assert changes[0].snapshot_id == "s1"


def test_step_finished_flags_budget_exhaustion(tmp_path) -> None:
    """act 更新中的 budget_exhausted 透传到 StepFinished。"""
    script = [_updates(act={"messages": [AIMessage(content="停下了")],
                            "budget_exhausted": True})]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    finished = next(e for e in events if isinstance(e, StepFinished))
    assert finished.budget_exhausted is True
    assert finished.text == "停下了"


# ---------------- 验证与修复 ----------------

def test_verification_failure_is_forwarded_with_issues(tmp_path) -> None:
    """验证失败事件带上合并后的 issues 文案。"""
    script = [_updates(verify={"verification": {
        "status": "failed", "command": "pytest -q", "summary": "1 failed",
        "issues": [{"location": "a.py:3", "message": "boom"}],
    }})]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    verification = next(e for e in events if isinstance(e, Verification))
    assert verification.status == "failed"
    assert verification.ok is False
    assert verification.issues == ["a.py:3 boom"]


def test_empty_verification_update_is_ignored(tmp_path) -> None:
    """没跑验证时节点返回空 dict，不该发一个「跳过」事件出去。"""
    runtime, _ = _runtime(tmp_path, [_updates(verify={"verification": {}})])
    events = _run(_collect(runtime))
    assert not [e for e in events if isinstance(e, Verification)]


def test_repair_event_carries_the_failure_context(tmp_path) -> None:
    """repair 事件携带上一次验证的摘要与问题清单。"""
    script = [
        _updates(verify={"verification": {
            "status": "failed", "summary": "1 failed",
            "issues": [{"location": "a.py:3", "message": "boom"}],
        }}),
        _updates(repair={"retry": 1}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    repair = next(e for e in events if isinstance(e, RepairStarted))
    assert repair.attempt == 1
    assert repair.summary == "1 failed"
    assert repair.issues == ["a.py:3 boom"]


# ---------------- 挂起与恢复 ----------------

class _Interrupt:
    """极简中断替身，只保留 value 供事件翻译读取 requests。"""
    def __init__(self, value: dict) -> None:
        """保存中断的 value 供事件翻译读取。"""
        self.value = value


def test_interrupt_emits_approval_and_stops_without_run_finished(tmp_path) -> None:
    """触发审批挂起时只发 approval_requested，不发 run_finished。"""
    request = {"call_id": "c1", "tool": "shell_exec", "command": "pip install x",
               "level": "L2 变更性", "reason": "装依赖"}
    script = [
        _updates(act={"messages": [_tool_call("shell_exec", {"command": "pip install x"}, "c1")]}),
        _updates(__interrupt__=(_Interrupt({"requests": [request]}),)),
        _updates(respond={"messages": [AIMessage(content="不该到这")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    kinds = _kinds(events)
    assert "approval_requested" in kinds
    # 挂起时不能发 RunFinished —— 前端据此判断要 resume 而不是收工
    assert "run_finished" not in kinds

    approval = next(e for e in events if isinstance(e, ApprovalRequested))
    assert approval.request_id == "c1"
    assert approval.level == "L2 变更性"
    assert approval.tool == "shell_exec"


def test_resume_sends_a_command_payload(tmp_path) -> None:
    """resume 以 Command 负载恢复，并产出 run_finished。"""
    runtime, graph = _runtime(
        tmp_path, [_updates(respond={"messages": [AIMessage(content="好了")]})]
    )
    events = _run(_collect_resume(runtime, {"c1": True}))

    payload = graph.payloads[-1]
    assert type(payload).__name__ == "Command"
    assert payload.resume == {"c1": True}
    assert events[-1].type == "run_finished"


def test_resume_does_not_emit_run_start_audit(tmp_path) -> None:
    """resume 不重复写 run_start 审计记录。"""
    runtime, _ = _runtime(tmp_path, [_updates(respond={"messages": [AIMessage(content="x")]})])
    _run(_collect(runtime))
    _run(_collect_resume(runtime, {"c1": True}))

    kinds = [r.kind for r in read_records(runtime.audit_path)]
    assert kinds.count("run_start") == 1


def test_run_end_audit_records_token_usage(tmp_path) -> None:
    """把模型回报的 token 用量累计进 run_end 审计（不引入 tokenizer）。"""
    script = [
        _updates(act={"messages": [AIMessage(
            content="",
            usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
        )]}),
        _updates(respond={"messages": [AIMessage(
            content="done",
            usage_metadata={"input_tokens": 30, "output_tokens": 10, "total_tokens": 40},
        )]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    _run(_collect(runtime))

    end = next(r for r in read_records(runtime.audit_path) if r.kind == "run_end")
    assert (end.input_tokens, end.output_tokens) == (130, 30)


def test_finish_events_records_grounding_metrics(tmp_path) -> None:
    """收尾按 grounding_evidence 累计答复数、引用数与未验证比例。"""
    from ubismart.platform import observability

    before_answers = observability.snapshot().get(
        "agent_grounding_answers_total", 0
    )
    before_refs = observability.snapshot().get(
        "agent_grounding_answer_refs_total", 0
    )
    runtime, _ = _runtime(
        tmp_path,
        [
            _updates(
                respond={
                    "messages": [AIMessage(content="见 src/missing.py:12")],
                    "grounding_evidence": {"total": 2, "unverified": 1},
                }
            )
        ],
    )
    _run(_collect(runtime))

    assert (
        observability.snapshot()["agent_grounding_answers_total"]
        == before_answers + 1
    )
    assert (
        observability.snapshot()["agent_grounding_answer_refs_total"]
        == before_refs + 2
    )
    assert observability.snapshot()["agent_grounding_unverified_ratio"] == 0.5


def test_run_without_grounding_evidence_is_not_counted(tmp_path) -> None:
    """旧 checkpoint / 异常收尾不参与分母，避免把“没检查”算成 clean。"""
    from ubismart.platform import observability

    runtime, _ = _runtime(
        tmp_path, [_updates(respond={"messages": [AIMessage(content="x")]})]
    )
    before = observability.snapshot().get("agent_grounding_answers_total", 0)
    _run(_collect(runtime))
    after = observability.snapshot().get("agent_grounding_answers_total", 0)

    assert after == before


def test_run_end_has_no_token_fields_when_provider_omits_usage(tmp_path) -> None:
    """provider 未回报用量时 run_end 的 token 字段为空。"""
    runtime, _ = _runtime(tmp_path, [_updates(respond={"messages": [AIMessage(content="x")]})])
    _run(_collect(runtime))
    end = next(r for r in read_records(runtime.audit_path) if r.kind == "run_end")
    assert end.input_tokens is None and end.output_tokens is None


def test_token_usage_accumulates_across_suspend_and_resume(tmp_path) -> None:
    """挂起前那一段的用量不能丢。

    两个计数器曾经是 `_stream` 的局部变量，挂起时 `return` 把它们一起丢掉，
    resume 后的收尾只记恢复段。而挂起最常见于 L2/L3 审批 —— 恰恰是最费 token
    的路径，于是成本口径会系统性偏低。
    """
    request = {"call_id": "c1", "tool": "shell_exec", "command": "pip install x",
               "level": "L2 变更性", "reason": "装依赖"}
    runtime, graph = _runtime(tmp_path, [
        _updates(act={"messages": [AIMessage(
            content="",
            tool_calls=[{"name": "shell_exec", "args": {"command": "pip install x"}, "id": "c1"}],
            usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
        )]}),
        _updates(__interrupt__=(_Interrupt({"requests": [request]}),)),
    ])
    first = _run(_collect(runtime))
    assert "run_finished" not in _kinds(first)  # 确实挂起了

    # 恢复段：模型给出最终答复，也回报了用量
    graph.script = [_updates(respond={"messages": [AIMessage(
        content="好了",
        usage_metadata={"input_tokens": 30, "output_tokens": 10, "total_tokens": 40},
    )]})]
    second = _run(_collect_resume(runtime, {"c1": True}))

    end = next(e for e in second if isinstance(e, RunFinished))
    assert (end.input_tokens, end.output_tokens) == (130, 30)

    # 审计与事件同源：两边都应是 130/30
    audit_end = next(r for r in read_records(runtime.audit_path) if r.kind == "run_end")
    assert (audit_end.input_tokens, audit_end.output_tokens) == (130, 30)


def test_run_failed_carries_token_usage(tmp_path) -> None:
    """失败的那一轮花费可能最多（反复重试、长上下文）。

    把它排除在成本口径外，均值就只由成功的任务贡献 —— 越难的任务系统性地
    越"便宜"，这正是评测最需要避免的偏差。
    """
    boom = RuntimeError("模型炸了")
    script = [
        _updates(act={"messages": [AIMessage(
            content="",
            usage_metadata={"input_tokens": 70, "output_tokens": 5, "total_tokens": 75},
        )]}),
        ("updates", boom),
    ]
    runtime, _ = _runtime(tmp_path, script, error=boom)

    failed = _run(_collect(runtime))[-1]
    assert isinstance(failed, RunFailed)
    assert (failed.input_tokens, failed.output_tokens) == (70, 5)


def test_resume_is_capped_per_thread(tmp_path) -> None:
    """恢复次数有上限，防止前端反复 resume 绕开 recursion_limit。"""
    runtime, _ = _runtime(
        tmp_path, [_updates(respond={"messages": [AIMessage(content="x")]})], max_resumes=1
    )
    first = _run(_collect_resume(runtime, {"c1": True}))
    assert not any(isinstance(e, RunFailed) for e in first)

    second = _run(_collect_resume(runtime, {"c1": True}))
    assert isinstance(second[0], RunFailed)
    assert "上限" in second[0].message


def test_fresh_run_resets_resume_counter(tmp_path) -> None:
    """新 run 把恢复计数清零，之后的 resume 仍可用。"""
    runtime, _ = _runtime(
        tmp_path, [_updates(respond={"messages": [AIMessage(content="x")]})], max_resumes=1
    )
    _run(_collect_resume(runtime, {"c1": True}))  # 用掉一次
    _run(_collect(runtime))                        # 新一轮应把计数清零

    again = _run(_collect_resume(runtime, {"c1": True}))
    assert not any(isinstance(e, RunFailed) for e in again)


def test_fresh_run_resets_per_run_state(tmp_path) -> None:
    """checkpoint 会保留上一轮没覆盖的键：必须是每轮显式归零。"""
    runtime, graph = _runtime(
        tmp_path, [_updates(respond={"messages": [AIMessage(content="x")]})]
    )
    _run(_collect(runtime))

    payload = graph.payloads[-1]
    assert payload["contract"] == {}
    assert payload["contract_unknowns"] == []
    assert payload["contract_review"] == {}
    assert payload["plan_review_failed"] is False
    assert payload["loop_abort"] == {}
    assert payload["verification"] == {}
    assert payload["review"] == {}
    assert payload["last_verification"] == {}
    assert payload["plan"] == []
    assert payload["plan_kinds"] == []
    assert payload["step_idx"] == 0
    assert payload["review_watermark"] == ""
    assert payload["control_checkpoints"] == []
    assert payload["budget_snapshot"] == {}
    assert payload["budget_abort"] == {}
    assert payload["estimation_card"] == {}
    assert payload["steering_aborted"] is False


def test_plan_survives_resume_for_step_events(tmp_path) -> None:
    """挂起恢复后，advance 发出的 StepStarted 仍要带上计划文案。

    否则恢复后的步进事件会退化成 total=0、空文案（前端看不到"第几步、做什么"）。
    """
    request = {"call_id": "c1", "tool": "shell_exec", "command": "pip install x",
               "level": "L2 变更性", "reason": "装依赖"}
    run_script = [
        _updates(planner={"plan": ["第一步", "第二步"]}),
        _updates(act={"messages": [
            _tool_call("shell_exec", {"command": "pip install x"}, "c1")
        ]}),
        _updates(__interrupt__=(_Interrupt({"requests": [request]}),)),
    ]
    resume_script = [
        _updates(tools={"messages": [_shell_result("c1", decision="approved")]}),
        _updates(verify={"verification": {"status": "ok", "command": "pytest", "summary": "OK"}}),
        _updates(advance={"step_idx": 1}),
        _updates(respond={"messages": [AIMessage(content="完成")]}),
    ]
    runtime, _ = _runtime(tmp_path, run_script)
    _run(_collect(runtime))

    runtime._graph = FakeGraph(resume_script)
    events = _run(_collect_resume(runtime, {"c1": True}))

    steps = [e for e in events if isinstance(e, StepStarted)]
    assert steps, "恢复后应仍发出 StepStarted"
    assert (steps[-1].index, steps[-1].total, steps[-1].text) == (1, 2, "第二步")


def test_approved_tool_call_keeps_args_across_resume(tmp_path) -> None:
    """需要审批的调用跨 run/resume 后，审计仍要记到命令参数。

    这类调用在挂起时结束一次 `_stream`、resume 时才执行，恰恰是风险最高的一批；
    配对表若只活在 `_stream` 局部，恢复后 args 会退化成空 dict。
    """
    request = {"call_id": "c1", "tool": "shell_exec", "command": "pip install x",
               "level": "L2 变更性", "reason": "装依赖"}
    run_script = [
        _updates(act={"messages": [
            _tool_call("shell_exec", {"command": "pip install x", "reason": "装依赖"}, "c1")
        ]}),
        _updates(__interrupt__=(_Interrupt({"requests": [request]}),)),
    ]
    resume_script = [
        _updates(tools={"messages": [ToolMessage(
            content="installed",
            tool_call_id="c1",
            name="shell_exec",
            artifact=ShellArtifact(
                command="pip install x", ok=True, decision="approved",
                exit_code=0, level=2, level_label="L2 变更性",
            ).model_dump(),
        )]}),
        _updates(respond={"messages": [AIMessage(content="好了")]}),
    ]
    runtime, _ = _runtime(tmp_path, run_script)
    _run(_collect(runtime))

    runtime._graph = FakeGraph(resume_script)  # 模拟 resume 进入另一次 _stream
    _run(_collect_resume(runtime, {"c1": True}))

    call = next(r for r in read_records(runtime.audit_path) if r.kind == "tool_call")
    assert call.decision == "approved"
    assert call.call_id == "c1"
    assert call.args["command"] == "pip install x"
    assert call.args["reason"] == "装依赖"
    assert call.level == "L2 变更性"


def test_pending_call_args_survive_a_process_restart(tmp_path) -> None:
    """新进程 resume 时没有内存配对表，必须从 checkpoint 的 tool_calls 恢复。"""
    request = {"call_id": "c1", "tool": "shell_exec", "command": "pip install x",
               "level": "L2 变更性", "reason": "装依赖"}
    run_script = [
        _updates(act={"messages": [
            _tool_call("shell_exec", {"command": "pip install x", "reason": "装依赖"}, "c1")
        ]}),
        _updates(__interrupt__=(_Interrupt({"requests": [request]}),)),
    ]
    resume_script = [
        _updates(tools={"messages": [ToolMessage(
            content="installed",
            tool_call_id="c1",
            name="shell_exec",
            artifact=ShellArtifact(
                command="pip install x", ok=True, decision="approved",
                exit_code=0, level=2, level_label="L2 变更性",
            ).model_dump(),
        )]}),
        _updates(respond={"messages": [AIMessage(content="好了")]}),
    ]
    runtime, _ = _runtime(tmp_path, run_script)
    _run(_collect(runtime))

    # 模拟进程重启：内存里的配对表不存在了。
    runtime._pending_calls.clear()

    async def _prior(_thread_id: str) -> dict:
        """模拟重启后从 checkpoint 读回的历史状态。"""
        return {"messages": [AIMessage(
            content="",
            tool_calls=[{
                "name": "shell_exec",
                "args": {"command": "pip install x", "reason": "装依赖"},
                "id": "c1",
            }],
        )]}

    runtime._prior_state = _prior  # type: ignore[assignment]
    runtime._graph = FakeGraph(resume_script)
    events = _run(_collect_resume(runtime, {"c1": True}))

    started = [e for e in events if isinstance(e, ToolCallStarted)]
    assert any(
        e.call_id == "c1" and e.args["command"] == "pip install x" for e in started
    )

    call = next(r for r in read_records(runtime.audit_path) if r.kind == "tool_call")
    assert call.args["command"] == "pip install x"
    assert call.args["reason"] == "装依赖"


def test_plan_survives_resume_after_process_restart(tmp_path) -> None:
    """新进程没有 _progress：plan/step_idx 必须从 checkpoint 恢复。"""
    resume_script = [
        _updates(
            tools={
                "messages": [
                    _shell_result("c1"),
                ]
            }
        ),
        _updates(advance={"step_idx": 1}),
        _updates(respond={"messages": [AIMessage(content="好了")]}),
    ]
    runtime, _ = _runtime(tmp_path, resume_script)

    async def _prior(_thread_id: str) -> dict:
        """模拟重启后含计划与步号的 checkpoint 状态。"""
        return {
            "messages": [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "shell_exec",
                            "args": {"command": "ls"},
                            "id": "c1",
                        }
                    ],
                )
            ],
            "plan": ["第一步", "第二步"],
            "plan_kinds": ["implement", "intermediate"],
            "step_idx": 0,
            "last_verification": {"status": "ok", "summary": "1 passed"},
        }

    runtime._prior_state = _prior  # type: ignore[assignment]
    runtime._progress.clear()
    runtime._pending_calls.clear()

    events = _run(_collect_resume(runtime, {"c1": True}))

    started = [
        event for event in events if isinstance(event, StepStarted)
    ]
    assert any(
        event.index == 1 and event.total == 2 and event.text == "第二步"
        for event in started
    )
    # 恢复出的 step_open 让挂起步骤有配对收口。
    assert any(
        isinstance(event, StepFinished) and event.index == 0
        for event in events
    )


def test_resume_restores_deadline_and_tolerates_old_checkpoints(
    tmp_path, monkeypatch
) -> None:
    """resume 从 checkpoint 恢复并顺延 deadline；旧 checkpoint 无字段时不报错。"""
    runtime, _ = _runtime(tmp_path, [])

    async def prior_with_deadline(_thread_id: str) -> dict:
        """返回含 deadline 与旧时间戳的 checkpoint。"""
        return {
            "run_deadline_at": time.time() + 30,
            "__checkpoint_ts__": time.time() - 1000,
        }

    async def prior_without_deadline(_thread_id: str) -> dict:
        """返回不含 deadline 的旧格式 checkpoint。"""
        return {}

    async def drain(progress: dict) -> None:
        """消费 _prepare_stream_state 的输出以触发状态准备。"""
        async for _ in runtime._prepare_stream_state(
            THREAD, {}, progress, False
        ):
            pass

    progress: dict = {}
    monkeypatch.setattr(runtime, "_prior_state", prior_with_deadline)
    asyncio.run(drain(progress))
    # 原 deadline 只剩 30s；挂起 1000s 后应顺延到约 1030s。
    assert 1025 < progress["deadline_at"] - time.monotonic() <= 1031

    old_progress: dict = {}
    monkeypatch.setattr(runtime, "_prior_state", prior_without_deadline)
    asyncio.run(drain(old_progress))
    assert "deadline_at" not in old_progress


def test_resume_extends_deadline_by_the_suspension_wait(
    tmp_path, monkeypatch
) -> None:
    """审批等待不计入总时限：resume 的 Command 要把 deadline 顺延。"""
    runtime, _ = _runtime(tmp_path, [])
    now_mono = time.monotonic()
    now_wall = time.time()
    runtime._progress[THREAD] = {
        "deadline_at": now_mono + 100,
        "suspended_monotonic": now_mono - 1000,
    }

    async def _prior(_thread_id: str) -> dict:
        """返回含 deadline 与挂起前时间戳的 checkpoint。"""
        return {
            "run_deadline_at": now_wall + 100,
            "__checkpoint_ts__": now_wall - 1000,
        }

    runtime._prior_state = _prior  # type: ignore[assignment]
    graph = FakeGraph(
        [_updates(respond={"messages": [AIMessage(content="x")]})]
    )
    runtime._graph = graph

    events = _run(_collect_resume(runtime, {"c1": True}))

    command = graph.payloads[0]
    assert isinstance(command, Command)
    assert command.update is not None
    assert command.update["run_deadline_at"] >= now_wall + 1099
    assert not any(isinstance(event, RunFailed) for event in events)


def test_graph_recursion_error_reports_actionable_message(tmp_path) -> None:
    """GraphRecursionError 转成含 recursion_limit/checkpoint 提示的 RunFailed。"""
    error = GraphRecursionError("Recursion limit reached")
    runtime, _ = _runtime(tmp_path, [("updates", error)], error=error)

    events = _run(_collect(runtime))

    failed = [event for event in events if isinstance(event, RunFailed)]
    assert failed
    assert "recursion_limit" in failed[-1].message
    assert "checkpoint" in failed[-1].message


def test_a_second_concurrent_stream_is_rejected(tmp_path) -> None:
    """工作区锁可重入，不能挡住同一 runtime 的并发 resume；需要独立闸门。"""
    runtime, graph = _runtime(
        tmp_path,
        [_updates(respond={"messages": [AIMessage(content="完成")]})],
    )
    runtime._stream_active = True

    events = _run(_collect_resume(runtime, {"c1": True}))

    assert isinstance(events[0], RunFailed)
    assert "已有正在执行" in events[0].message
    assert graph.payloads == []


def test_stream_flag_is_released_after_a_run(tmp_path) -> None:
    """run 结束后释放流活跃标记。"""
    runtime, _ = _runtime(
        tmp_path,
        [_updates(respond={"messages": [AIMessage(content="完成")]})],
    )

    _run(_collect(runtime))

    assert runtime._stream_active is False


def test_two_real_resumes_cannot_drive_the_same_graph(tmp_path) -> None:
    """不是标记级测试：第一个流真的卡在 astream 里，第二个 resume 必须被拒绝。"""
    started = asyncio.Event()
    release = asyncio.Event()

    class _BlockingGraph:
        """卡在 astream 里的假图，用于验证并发 resume 被拒绝。"""
        async def astream(
            self, payload, config=None, stream_mode=None, subgraphs=None
        ):  # noqa: ANN001
            """卡在 astream 中，直到外部释放才继续。"""
            started.set()
            await release.wait()
            yield _updates(respond={"messages": [AIMessage(content="完成")]})

    runtime, _ = _runtime(tmp_path, [])
    runtime._graph = _BlockingGraph()

    async def scenario() -> None:
        """并发发起两次 resume，断言第二次被拒绝。"""
        first = asyncio.create_task(_collect(runtime))
        await asyncio.wait_for(started.wait(), 2)

        second = await _collect_resume(runtime, {"c1": True})
        assert isinstance(second[0], RunFailed)
        assert "已有正在执行" in second[0].message

        release.set()
        events = await asyncio.wait_for(first, 2)
        assert isinstance(events[-1], RunFinished)

    asyncio.run(scenario())


# ---------------- 异常 ----------------

class _BoomMemory:
    """读取即抛异常的记忆替身，用于验证降级路径。"""
    last_unsafe: list[str] = []

    def load(self) -> list[str]:
        """读取即抛错，用于验证降级路径。"""
        raise RuntimeError("记忆文件读不了")

    def search(self, query: str = "", limit: int = 8) -> list[str]:
        """检索即抛错，用于验证降级路径。"""
        raise RuntimeError("记忆文件读不了")


def test_thread_state_is_released_when_the_run_finishes(tmp_path) -> None:
    """收尾后必须清掉按 thread_id 累积的状态。

    `_pending_calls` / `_progress` 只为「挂起与恢复是两次 `_stream`」而存在，
    跑完就再无用处。TUI 一个进程能跑几十轮，不清只增不减。
    """
    runtime, _ = _runtime(tmp_path, [_updates(respond={"messages": [AIMessage(content="完成")]})])
    runtime._pending_calls[THREAD] = {"stale": None}  # type: ignore[dict-item]
    runtime._resume_counts[THREAD] = 1

    _run(_collect(runtime))

    assert runtime._pending_calls == {}
    assert runtime._progress == {}
    # 恢复次数**不清**：它护栏的是「跑完还继续 resume」，清了就形同虚设
    assert runtime._resume_counts == {THREAD: 0}


def test_thread_state_is_released_when_the_run_fails(tmp_path) -> None:
    """run 失败后同样清理按 thread 累积的状态。"""
    boom = RuntimeError("模型炸了")
    script = [_updates(act={"messages": [AIMessage(content="x")]})]
    script.append(("updates", boom))
    runtime, _ = _runtime(tmp_path, script, error=boom)
    runtime._pending_calls[THREAD] = {"stale": None}  # type: ignore[dict-item]

    events = _run(_collect(runtime))

    assert isinstance(events[-1], RunFailed)
    assert runtime._pending_calls == {}
    assert runtime._progress == {}


def test_thread_state_survives_a_suspension(tmp_path) -> None:
    """反过来：挂起时**不能**清 —— resume 是另一次 _stream，全靠这些状态续上。"""
    request = {"call_id": "c1", "tool": "shell_exec", "command": "pip install x",
               "level": "L2 变更性", "reason": "装依赖"}
    script = [
        _updates(act={"messages": [
            _tool_call("shell_exec", {"command": "pip install x"}, "c1")
        ]}),
        _updates(__interrupt__=(_Interrupt({"requests": [request]}),)),
    ]
    runtime, _ = _runtime(tmp_path, script)

    _run(_collect(runtime))

    assert THREAD in runtime._pending_calls
    assert THREAD in runtime._progress


def test_memory_read_failure_degrades_to_empty(tmp_path) -> None:
    """记忆是增强信息：读取失败按空记忆继续，不阻断整轮。"""
    runtime, _ = _runtime(
        tmp_path,
        [_updates(respond={"messages": [AIMessage(content="仍然完成")]})],
    )
    runtime._memory = _BoomMemory()  # type: ignore[assignment]

    events = _run(_collect(runtime))

    assert isinstance(events[-1], RunFinished)
    assert events[-1].answer == "仍然完成"
    records = read_records(AuditLogger(tmp_path).path, limit=0)
    assert any(
        record.kind == "recovery" and "记忆读取失败" in record.detail
        for record in records
    )


def test_graph_failure_becomes_run_failed(tmp_path) -> None:
    """图执行异常转成携带异常类型与信息的 RunFailed。"""
    boom = RuntimeError("模型炸了")
    script = [_updates(act={"messages": [AIMessage(content="x")]})]
    script.append(("updates", boom))
    runtime, _ = _runtime(tmp_path, script, error=boom)

    events = _run(_collect(runtime))
    failed = events[-1]
    assert isinstance(failed, RunFailed)
    assert "RuntimeError" in failed.message and "模型炸了" in failed.message


def test_audit_write_failure_surfaces_as_run_failed(tmp_path) -> None:
    """审计有缺口是这个项目不能接受的失败模式：宁可显式失败也不静默丢记录。"""
    blocker = tmp_path / "blocked"
    blocker.write_text("我是个文件，不是目录", encoding="utf-8")
    # 这条用例只验证审计失败；工作区锁的 fail-closed 在
    # test_runtime_orchestrator 里单独覆盖。
    settings = Settings(_env_file=None, workspace_lock_enabled=False)
    runtime = AgentRuntime(
        settings, workspace="/mnt/d/proj", audit=AuditLogger(blocker / "audit")
    )
    runtime._graph = FakeGraph([_updates(respond={"messages": [AIMessage(content="x")]})])
    _no_wsl(runtime)

    events = _run(_collect(runtime))
    assert isinstance(events[-1], RunFailed)
    assert "审计日志写入失败" in events[-1].message


def test_failed_run_cancels_active_tools_before_releasing_the_lock(
    tmp_path, monkeypatch
) -> None:
    """失败收尾先取消活跃工具、再释放工作区锁。"""
    boom = RuntimeError("boom")
    runtime, _ = _runtime(
        tmp_path,
        [("updates", boom)],
        error=boom,
        workspace_lock_enabled=False,
    )
    calls: list[str] = []
    monkeypatch.setattr(
        runtime._sandbox,
        "cancel_active",
        lambda: calls.append("cancel"),
        raising=False,
    )
    monkeypatch.setattr(
        runtime, "_release_workspace_lock", lambda: calls.append("release")
    )

    events = _run(_collect(runtime))

    assert isinstance(events[-1], RunFailed)
    assert calls == ["cancel", "release"]


def test_normal_run_does_not_cancel_active_tools(tmp_path, monkeypatch) -> None:
    """正常结束不触发工具取消。"""
    runtime, _ = _runtime(
        tmp_path,
        [_updates(respond={"messages": [AIMessage(content="x")]})],
        workspace_lock_enabled=False,
    )
    calls: list[str] = []
    monkeypatch.setattr(
        runtime._sandbox,
        "cancel_active",
        lambda: calls.append("cancel"),
        raising=False,
    )

    _run(_collect(runtime))

    assert calls == []


def test_closing_the_stream_cancels_active_tools(
    tmp_path, monkeypatch
) -> None:
    """消费方提前关闭流时取消仍在运行的工具。"""
    runtime, _ = _runtime(
        tmp_path,
        [_updates(respond={"messages": [AIMessage(content="x")]})],
        workspace_lock_enabled=False,
    )
    calls: list[str] = []
    monkeypatch.setattr(
        runtime._sandbox,
        "cancel_active",
        lambda: calls.append("cancel"),
        raising=False,
    )

    async def scenario() -> None:
        """取一个事件后关闭流，触发工具取消。"""
        stream = runtime.run("x", thread_id=THREAD)
        await stream.__anext__()
        await stream.aclose()

    asyncio.run(scenario())
    assert calls == ["cancel"]


def test_regression_capture_failure_does_not_escape(
    tmp_path, monkeypatch
) -> None:
    """回归采集发生在 RunFinished 之后；失败不能变成第二个终态事件。"""
    runtime, _ = _runtime(tmp_path, [])

    def boom(*_args, **_kwargs):
        """模拟回归采集写盘失败。"""
        raise RuntimeError("disk full")

    monkeypatch.setattr(
        "ubismart.runtime.stream.record_trajectory", boom
    )
    ctx = SimpleNamespace(
        thread_id=THREAD,
        progress={"orchestration_metrics": {"verify_failures": 1}},
    )

    asyncio.run(runtime._capture_regression(ctx))


def test_audit_flush_failure_at_finish_becomes_run_failed(
    tmp_path, monkeypatch
) -> None:
    """收尾刷盘失败不能裸抛给前端；必须以 RunFailed 收场。"""
    runtime, _ = _runtime(
        tmp_path,
        [_updates(respond={"messages": [AIMessage(content="x")]})],
    )

    def boom(*_args, **_kwargs):
        """模拟审计刷盘失败。"""
        raise AuditError("审计异步写入失败：disk full")

    monkeypatch.setattr(runtime.audit, "flush", boom)

    events = _run(_collect(runtime))

    assert isinstance(events[-1], RunFailed)
    assert "disk full" in events[-1].message
    assert not any(isinstance(event, RunFinished) for event in events)
    assert sum(isinstance(event, StepFinished) for event in events) <= 1


# ---------------- trace 配置 ----------------

def test_run_config_carries_trace_metadata(tmp_path) -> None:
    """传给图的 config 带 run_name/tags/metadata 与 thread_id。"""
    runtime, graph = _runtime(tmp_path, [])
    _run(_collect(runtime))

    config = graph.configs[-1]
    assert config["run_name"] == f"agent:{THREAD}"
    assert "ubismart" in config["tags"]
    assert config["metadata"]["thread_id"] == THREAD
    assert config["configurable"]["thread_id"] == THREAD


# ---------------- 审计完整性 ----------------

def test_audit_records_the_whole_run(tmp_path) -> None:
    """整轮审计覆盖 run_start→run_end，并统一补齐 workspace。"""
    script = [
        _updates(planner={"plan": ["一步"]}),
        _updates(act={"messages": [_tool_call("shell_exec", {"command": "ls"}, "c1")]}),
        _updates(tools={"messages": [_shell_result("c1")]}),
        _updates(verify={"verification": {"status": "ok", "command": "pytest", "summary": "OK"}}),
        _updates(respond={"messages": [AIMessage(content="完成")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    _run(_collect(runtime, "看看目录"))

    records = read_records(runtime.audit_path)
    kinds = [r.kind for r in records]
    assert kinds[0] == "run_start"
    assert kinds[-1] == "run_end"
    assert {"plan", "tool_call", "verify"} <= set(kinds)

    start = records[0]
    assert start.thread_id == THREAD
    assert start.workspace == "/mnt/d/proj"
    assert start.detail == "看看目录"
    # run_end / tool_call 默认不带 workspace，写审计时统一补齐。
    assert records[-1].workspace == "/mnt/d/proj"
    tool_records = [r for r in records if r.kind == "tool_call"]
    assert tool_records and all(
        r.workspace == "/mnt/d/proj" for r in tool_records
    )


def test_audit_records_approved_decision(tmp_path) -> None:
    """审批通过的调用落审计，记 decision/call_id/args。"""
    script = [
        _updates(act={"messages": [_tool_call("shell_exec", {"command": "pip install x"}, "c1")]}),
        _updates(tools={"messages": [_shell_result("c1", decision="approved")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    _run(_collect(runtime))

    call = next(r for r in read_records(runtime.audit_path) if r.kind == "tool_call")
    assert call.decision == "approved"
    assert call.call_id == "c1"
    assert call.args["command"] == "pip install x"


def test_audit_record_for_unknown_tool_has_no_level(tmp_path) -> None:
    """未登记工具审计的 level 为空。"""
    script = [
        _updates(act={"messages": [_tool_call("nope", {}, "c1")]}),
        _updates(tools={"messages": [
            ToolMessage(content="没有这个工具", tool_call_id="c1", name="nope")
        ]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    _run(_collect(runtime))

    call = next(r for r in read_records(runtime.audit_path) if r.kind == "tool_call")
    assert call.tool == "nope"
    assert call.level == ""


@pytest.mark.parametrize("prompt", ["短", "很长" * 500])
def test_prompt_is_recorded_within_limits(tmp_path, prompt: str) -> None:
    """不同长度 prompt 都被截断到审计可接受范围内。"""
    runtime, _ = _runtime(tmp_path, [])
    _run(_collect(runtime, prompt))

    start = read_records(runtime.audit_path)[0]
    assert start.detail
    assert len(start.detail) <= 2100


# ---------------- 步骤事件配对（B5） ----------------


def _step_pairs(events: list[Event]) -> list[tuple[str, int]]:
    """把步骤事件压成 [("start"|"finish", index)]，用于断言配对关系。"""
    pairs: list[tuple[str, int]] = []
    for event in events:
        if isinstance(event, StepStarted):
            pairs.append(("start", event.index))
        elif isinstance(event, StepFinished):
            pairs.append(("finish", event.index))
    return pairs


def test_replan_that_cancels_the_current_step_closes_it(tmp_path) -> None:
    """计划被砍到当前这步之前时 act 再也不跑 —— 就地收口，别让进度条卡住。

    这条路径是「反复修复都做不成 → 重规划判定放弃」，真实存在：
    replan 返回 plan[:step_idx]，路由直接送 respond。
    """
    script = [
        _updates(planner={"plan": ["甲", "乙", "丙"]}),
        _updates(act={"messages": [AIMessage(content="甲做完了")]}),
        _updates(advance={"step_idx": 1}),
        _updates(act={"messages": [_tool_call("shell_exec", {"command": "ls"}, "c1")]}),
        _updates(tools={"messages": [_shell_result("c1")]}),
        _updates(verify={"verification": {"status": "failed", "summary": "1 failed"}}),
        _updates(repair={"retry": 1}),
        _updates(replan={"plan": ["甲"]}),
        _updates(respond={"messages": [AIMessage(content="收尾")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    # 每个 StepStarted 都有配对，且第 2 步是被放弃的
    assert _step_pairs(events) == [("start", 0), ("finish", 0), ("start", 1), ("finish", 1)]
    cancelled = [e for e in events if isinstance(e, StepFinished) and e.cancelled]
    assert len(cancelled) == 1
    assert cancelled[0].index == 1
    # 被放弃 ≠ 工具预算耗尽：它根本没试过，不能说成"试过但用完了"
    assert cancelled[0].budget_exhausted is False


def test_open_step_is_closed_before_run_finished(tmp_path) -> None:
    """兜底：任何让 act 没能收口的路径，都要在收尾前补上 StepFinished。"""
    script = [
        _updates(planner={"plan": ["甲", "乙"]}),
        _updates(respond={"messages": [AIMessage(content="收尾")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    assert _step_pairs(events) == [("start", 0), ("finish", 0)]
    assert isinstance(events[-1], RunFinished)


def test_open_step_is_closed_before_run_failed(tmp_path) -> None:
    """异常路径同样要收口 —— 否则前端会把它显示成「仍在运行」。"""
    boom = RuntimeError("模型炸了")
    script = [
        _updates(planner={"plan": ["甲", "乙"]}),
        _updates(act={"messages": [_tool_call("shell_exec", {"command": "ls"}, "c1")]}),
        ("updates", boom),
    ]
    runtime, _ = _runtime(tmp_path, script, error=boom)
    events = _run(_collect(runtime))

    assert _step_pairs(events) == [("start", 0), ("finish", 0)]
    assert isinstance(events[-1], RunFailed)


def test_a_completed_run_emits_no_extra_step_finished(tmp_path) -> None:
    """正常路径不能因为加了兜底就多冒出一个 StepFinished。"""
    script = [
        _updates(planner={"plan": ["甲", "乙"]}),
        _updates(act={"messages": [AIMessage(content="甲做完了")]}),
        _updates(advance={"step_idx": 1}),
        _updates(act={"messages": [AIMessage(content="乙做完了")]}),
        _updates(respond={"messages": [AIMessage(content="收尾")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    assert _step_pairs(events) == [
        ("start", 0), ("finish", 0), ("start", 1), ("finish", 1),
    ]
    assert not [e for e in events if isinstance(e, StepFinished) and e.cancelled]


# ---------------- 验证「ok」口径（B7） ----------------


@pytest.mark.parametrize("status", ["ok", "skipped", "not_configured", "failed"])
def test_verification_ok_agrees_with_the_audit_record(tmp_path, status: str) -> None:
    """事件与审计必须对同一次验证给出同样的结论 —— 审计是可信来源。

    曾经事件按 `status in (ok, skipped, not_configured)` 判、审计按 `== "ok"` 判，
    于是「没跑验证」在两边结论相反，事后对账对不上。
    """
    script = [_updates(verify={"verification": {
        "status": status, "command": "pytest -q", "summary": "s",
    }})]
    runtime, _ = _runtime(tmp_path, script)
    events = _run(_collect(runtime))

    event = next(e for e in events if isinstance(e, Verification))
    record = next(r for r in read_records(runtime.audit_path) if r.kind == "verify")
    assert event.ok == record.ok
    expected = {"ok": True, "failed": False}.get(status)  # 其余的「没验证」= None
    assert event.ok is expected


def test_not_running_verification_is_not_a_failure(tmp_path) -> None:
    """skipped / not_configured 是「没验证」—— 既不算失败，也不算通过。

    记成 `True` 会让验证缺口在账上看不出来；记成 `False` 又会被读成"改了但没通过"。
    所以是 `None`（未知/不适用），路由那边另有口径（不拦）。
    """
    runtime, _ = _runtime(tmp_path, [
        _updates(verify={"verification": {"status": "skipped", "summary": "没有改动"}}),
    ])
    events = _run(_collect(runtime))

    record = next(r for r in read_records(runtime.audit_path) if r.kind == "verify")
    assert record.ok is None
    event = next(e for e in events if isinstance(e, Verification))
    assert event.ok is None


def test_namespaced_subgraph_updates_are_translated(tmp_path) -> None:
    """subgraphs=True 时内层节点更新带 namespace；翻译逻辑不能因此丢失。"""
    runtime, _ = _runtime(
        tmp_path,
        [
            (
                ("orchestrator:abc",),
                "updates",
                {
                    "select_workflow": {
                        "workflow": "parallel_readonly",
                        "workflow_reason": "多交付物",
                    }
                },
            ),
            ((), "updates", {"respond": {"messages": [AIMessage(content="完成")]}}),
        ],
    )
    events = _run(_collect(runtime))

    selected = next(e for e in events if isinstance(e, WorkflowSelected))
    assert selected.workflow == "parallel_readonly"
    assert isinstance(events[-1], RunFinished)


def test_subgraph_interrupt_is_not_emitted_twice(tmp_path) -> None:
    """子图中断会同时出现在带 namespace 和父图更新里，必须按 id 去重。"""
    request = {
        "call_id": "c1",
        "tool": "shell_exec",
        "command": "pip install x",
        "level": "L2 变更性",
        "reason": "装依赖",
    }
    item = Interrupt(value={"requests": [request]}, id="interrupt-1")
    runtime, _ = _runtime(
        tmp_path,
        [
            (("orchestrator:abc",), "updates", {"__interrupt__": (item,)}),
            ((), "updates", {"__interrupt__": (item,)}),
        ],
    )
    events = _run(_collect(runtime))

    approvals = [e for e in events if isinstance(e, ApprovalRequested)]
    assert len(approvals) == 1
    assert approvals[0].request_id == "c1"
    assert not any(isinstance(e, RunFinished) for e in events)


def test_cards_are_emitted_alongside_domain_events(tmp_path) -> None:
    """通知卡片与领域事件并存，首卡与完成卡都在。"""
    script = [
        _updates(planner={"plan": ["做"]}),
        _updates(respond={"messages": [AIMessage(content="好了")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)

    events = _run(_collect(runtime))
    cards = [event for event in events if isinstance(event, CardEvent)]

    assert cards, "至少应有首卡与完成卡"
    assert cards[0].kind in {"progress", "estimate"}
    assert cards[0].card_id
    assert any(card.kind == "done" for card in cards)


def test_rollback_rewinds_after_the_stream_stops(tmp_path, monkeypatch) -> None:
    """流停止后执行回退，并写终态提示不再承诺 resume。"""
    calls: list[int] = []

    async def fake_rewind(thread_id, *, checkpoint_id="", steps=1):
        """记录回退步数并返回固定的检查点 ID。"""
        calls.append(steps)
        return "ckpt-1"

    script = [
        _updates(
            steering_dispatch={
                "steering_cancelled": True,
                "steering_rollback_steps": 2,
                "steering_applied": [
                    {"action": "rollback", "detail": "准备回退"}
                ],
            }
        ),
        _updates(respond={"messages": [AIMessage(content="已停止")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    monkeypatch.setattr(runtime, "rewind", fake_rewind)

    events = _run(_collect(runtime))
    rollbacks = [
        event
        for event in events
        if isinstance(event, SteeringApplied) and event.action == "rollback"
    ]

    assert calls == [2]
    assert rollbacks
    assert "ckpt-1" in rollbacks[-1].detail
    # 回退是终态：收尾会清掉暂停标记，不能再承诺 resume。
    assert "本次运行已结束" in rollbacks[-1].detail
    assert "可 resume 继续" not in rollbacks[-1].detail


# ---------------- 场景画像（RFC-0013 P0） ----------------

def test_default_scenario_is_general_fallback(tmp_path) -> None:
    """无匹配时场景回退到 general 并标记来源。"""
    script = [
        ("messages", (AIMessageChunk(content="答案"), {"langgraph_node": "respond"})),
        _updates(respond={"messages": [AIMessage(content="答案")]}),
    ]
    runtime, graph = _runtime(tmp_path, script)

    _run(_collect(runtime, "把这个函数改快一点"))

    payload = graph.payloads[0]
    assert payload["scenario"] == "general"
    assert payload["scenario_source"] == "fallback"


def test_scenario_is_injected_and_audited(tmp_path) -> None:
    """用户指定场景注入 payload 并写入 run_start 审计。"""
    script = [
        ("messages", (AIMessageChunk(content="答案"), {"langgraph_node": "respond"})),
        _updates(respond={"messages": [AIMessage(content="答案")]}),
    ]
    runtime, graph = _runtime(tmp_path, script, scenario_profile="research")

    _run(_collect(runtime, "读一下这篇论文"))

    payload = graph.payloads[0]
    assert payload["scenario"] == "research"
    assert payload["scenario_source"] == "user"
    assert payload["scenario_signals"] == []
    assert "科研" in payload["scenario_prompt"]

    start = next(
        record
        for record in read_records(runtime.audit_path)
        if record.kind == "run_start"
    )
    assert start.scenario == "research"
    assert start.scenario_source == "user"


def test_workflow_override_forces_orchestrated(tmp_path) -> None:
    """workflow_override 强制 execution_mode 为 orchestrated。"""
    script = [
        ("messages", (AIMessageChunk(content="答案"), {"langgraph_node": "respond"})),
        _updates(respond={"messages": [AIMessage(content="答案")]}),
    ]
    runtime, graph = _runtime(tmp_path, script, workflow_override="orchestrated")

    _run(_collect(runtime, "把这个功能做完"))

    assert graph.payloads[0]["execution_mode"] == "orchestrated"


def test_explicit_script_scenario_forces_direct(tmp_path) -> None:
    """script 场景即使文件多也走 direct 执行路径。"""
    script = [
        ("messages", (AIMessageChunk(content="答案"), {"langgraph_node": "respond"})),
        _updates(respond={"messages": [AIMessage(content="答案")]}),
    ]
    runtime, _ = _runtime(tmp_path, script)
    decision = resolve_scenario(
        "写个脚本，同时处理 a.csv 和 b.csv", requested="script", file_count=100
    )

    _, execution_mode, _ = runtime._delegation_plan(
        "写个脚本，同时处理 a.csv 和 b.csv",
        RepoProfile(file_count=100),
        decision,
        plan_only=False,
    )

    assert execution_mode == "direct"
