"""planner 与 respond 节点：真正调用模型的那部分。

这两个节点的正文此前没被覆盖 —— act 的测试用 EchoLLM 绕过了结构化输出，
而 planner 的**规划失败降级**路径（模型反复给不出合法 JSON）尤其需要守住：
它必须退化成「整个请求当一步」，而不是让整张图崩掉。

降级还必须**可见**：早先的实现只降级不标记，于是多步工作流悄悄退化成单步，
而 `PlanCreated` 看上去完全正常 —— 只有翻审计才发现每次的计划都是请求原文。
下面的 `plan_degraded` 用例守的就是这一点。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ubismart.graph.nodes.act import make_act_node
from ubismart.graph.nodes.planner import TaskPlan, make_planner_node
from ubismart.graph.nodes.respond import (
    BUDGET_EXHAUSTED_NOTE,
    NO_CHANGES_NOTE,
    NO_CHANGES_SUFFIX,
    REPAIRS_EXHAUSTED,
    VERIFICATION_DISABLED_NOTE,
    VERIFICATION_FAILED_NOTE,
    VERIFICATION_MISSING_NOTE,
    make_respond_node,
)
from ubismart.graph.plan import PlanStepModel
from ubismart.llm.context import ContextBudget
from ubismart.llm.prompts import (
    DELEGATION_NOTE,
    DELEGATION_NOTE_DISABLED,
    DELEGATION_NOTE_NOT_EXPLORE,
    PLAIN_TEXT_FORMAT_NOTE,
    RESPOND_ANSWER_INSTRUCTION,
    RESPOND_ANSWER_PROMPT,
    RESPOND_TASK_INSTRUCTION,
    RESPOND_TASK_PROMPT,
    RICH_TEXT_FORMAT_NOTE,
)


class _FakeStructured:
    """模拟 with_structured_output(...).with_retry(...) 这条链。"""

    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[Any] = []

    def with_retry(self, **kwargs: Any) -> _FakeStructured:
        self.retry_kwargs = kwargs
        return self

    def invoke(self, messages: Any, config: Any = None) -> Any:
        self.calls.append(messages)
        if self.error is not None:
            raise self.error
        return self.result

    async def ainvoke(self, messages: Any, config: Any = None) -> Any:
        return self.invoke(messages, config)


class _FakeStructuredLLM:
    def __init__(self, structured: _FakeStructured) -> None:
        self._structured = structured

    def with_structured_output(self, schema: Any, **_kwargs: Any) -> _FakeStructured:
        # **_kwargs 吃掉 method=... ：planner 走的是 with_json_output()
        self.schema = schema
        return self._structured


class _FakeLLM:
    def __init__(self, reply: str = "答复") -> None:
        self.reply = reply
        self.seen: list[Any] = []

    def invoke(self, messages: Any, config: Any = None) -> AIMessage:
        self.seen = messages
        return AIMessage(content=self.reply)

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        return self.invoke(messages, config)


class _ScriptedLLM:
    """按顺序返回预设答复，并记录每次调用的消息。"""

    def __init__(
        self,
        replies: list[str],
        usage: list[dict[str, int] | None] | None = None,
    ) -> None:
        self.replies = list(replies)
        self.usage = list(usage or [])
        self.calls: list[Any] = []

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        self.calls.append(messages)
        content = self.replies.pop(0) if self.replies else "兜底"
        usage_metadata = self.usage.pop(0) if self.usage else None
        return AIMessage(content=content, usage_metadata=usage_metadata)


class _AsyncOnlyLLM:
    """只实现 `ainvoke`：一旦节点退回同步调用，这里立刻炸。"""

    def __init__(self, reply: Any = None) -> None:
        self.reply = reply if reply is not None else AIMessage(content="答复")
        self.calls = 0

    def invoke(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("不该走同步 invoke —— 那样 Ctrl-C 取消不了")

    def with_structured_output(self, schema: Any, **_kwargs: Any) -> _AsyncOnlyLLM:
        self.schema = schema
        return self

    def with_retry(self, **_kwargs: Any) -> _AsyncOnlyLLM:
        return self

    async def ainvoke(self, messages: Any, config: Any = None) -> Any:
        self.calls += 1
        return self.reply


def _sync(node):  # noqa: ANN001
    """planner / respond 是 async 节点（走 ainvoke 才能取消），单测里同步驱动。"""
    def wrapper(state, config=None):
        return asyncio.run(node(state, config))
    return wrapper


# ---------------- act 的委派提示 ----------------

def _delegate_state(**extra) -> dict:
    return {
        "messages": [HumanMessage(content="探索一下")],
        "plan": ["探索", "实现"],
        "plan_kinds": ["explore", "implement"],
        "step_idx": 0,
        "delegation_allowed": True,
        "delegation_budget": 2,
        **extra,
    }


class _FlakyLLM(_FakeLLM):
    """第一次调用抛瞬时错误，之后成功。"""

    def __init__(self, failures: int = 1, reply: str = "答复") -> None:
        super().__init__(reply)
        self.failures = failures
        self.calls = 0

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError("timed out")
        return self.invoke(messages, config)


def test_act_retries_a_transient_llm_error() -> None:
    llm = _FlakyLLM()

    out = _sync(
        make_act_node(
            llm,
            max_tool_rounds=5,
            retry_attempts=3,
            retry_base_delay=0,
        )
    )(_delegate_state(), None)

    assert llm.calls == 2
    assert out["transient_retries"] == 1
    assert out["messages"][-1].content == "答复"


def test_act_stops_retrying_at_the_attempt_limit() -> None:
    llm = _FlakyLLM(failures=99)

    with pytest.raises(TimeoutError):
        _sync(
            make_act_node(
                llm,
                max_tool_rounds=5,
                retry_attempts=1,
                retry_base_delay=0,
            )
        )(_delegate_state(), None)

    assert llm.calls == 1


def test_respond_marks_the_run_as_finished() -> None:
    out = _sync(make_respond_node(_FakeLLM()))(
        {"messages": [HumanMessage(content="hi")], "plan": ["一步"]},
        None,
    )
    assert out["run_status"] == "finished"


def test_act_injects_the_delegation_budget() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5, delegate_enabled=True))(
        _delegate_state(), None
    )
    assert DELEGATION_NOTE.format(max_calls=2) in llm.seen[0].content


def test_act_disables_delegation_for_small_repos() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5, delegate_enabled=True))(
        _delegate_state(delegation_allowed=False), None
    )
    assert DELEGATION_NOTE_DISABLED in llm.seen[0].content


def test_act_disables_delegation_outside_an_explore_step() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5, delegate_enabled=True))(
        _delegate_state(plan_kinds=["implement", "verify"]), None
    )
    assert DELEGATION_NOTE_NOT_EXPLORE in llm.seen[0].content


def test_act_tells_implement_steps_to_read_then_edit() -> None:
    """上下文被委派隔离后，主 agent 需要先读目标文件才能精确编辑。"""
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5))(
        _delegate_state(step_idx=1, plan_kinds=["explore", "implement"]), None
    )
    system = llm.seen[0].content
    assert "先对本步骤涉及的目标文件各做一次 file_read" in system
    assert "不要再做大范围探索" in system
    assert "只给结论都不算完成" in system


class _CountingLLM(_FakeLLM):
    def __init__(self, reply: str = "答复", *, raises: bool = False) -> None:
        super().__init__(reply)
        self.calls = 0
        self.raises = raises

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        self.calls += 1
        if self.raises:
            raise RuntimeError("forced tool_choice unsupported")
        return await super().ainvoke(messages, config)


def test_nudged_implement_step_forces_one_tool_call() -> None:
    normal = _CountingLLM()
    forced = _CountingLLM()
    node = make_act_node(normal, max_tool_rounds=5, forced_llm=forced)
    _sync(node)(
        _delegate_state(
            step_idx=1,
            plan_kinds=["explore", "implement"],
            empty_step_nudged=True,
            dirty=False,
            tool_rounds=0,
        ),
        None,
    )
    assert forced.calls == 1
    assert normal.calls == 0


def test_forced_tool_choice_is_not_repeated_after_the_first_round() -> None:
    normal = _CountingLLM()
    forced = _CountingLLM()
    node = make_act_node(normal, max_tool_rounds=5, forced_llm=forced)
    _sync(node)(
        _delegate_state(
            step_idx=1,
            plan_kinds=["explore", "implement"],
            empty_step_nudged=True,
            dirty=False,
            tool_rounds=1,
        ),
        None,
    )
    assert normal.calls == 1
    assert forced.calls == 0


def test_forced_tool_choice_falls_back_when_the_provider_rejects_it() -> None:
    normal = _CountingLLM()
    forced = _CountingLLM(raises=True)
    node = make_act_node(normal, max_tool_rounds=5, forced_llm=forced)
    _sync(node)(
        _delegate_state(
            step_idx=1,
            plan_kinds=["explore", "implement"],
            empty_step_nudged=True,
            dirty=False,
            tool_rounds=0,
        ),
        None,
    )
    assert forced.calls == 1
    assert normal.calls == 1


def test_implement_nudge_asks_for_a_read_then_edit() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5))(
        _delegate_state(
            step_idx=1,
            plan_kinds=["explore", "implement"],
            empty_step_nudged=True,
            dirty=False,
        ),
        None,
    )
    assert "先 file_read **本步骤要改的目标文件**" in llm.seen[0].content


# ---------------- planner ----------------

def _plan_state(prompt: str = "把计算器加个除法") -> dict:
    return {"messages": [HumanMessage(content=prompt)]}


def test_planner_uses_model_steps() -> None:
    structured = _FakeStructured(TaskPlan(steps=["读代码", "加函数", "跑测试"]))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))

    out = node(_plan_state(), None)
    assert out["plan"] == ["读代码", "加函数", "跑测试"]
    assert out["step_idx"] == 0
    assert out["retry"] == 0
    assert out["dirty"] is False
    assert out["file_dirty"] is False


def test_planner_keeps_orchestrator_merges_visible_to_verify_and_review() -> None:
    """编排合并过补丁时，主 agent 的第一步必须带上 dirty。

    否则 planner 一重置，verify/review 都会因 dirty=False 短路，合并进来的
    代码就绕过了两道质量关。
    """
    structured = _FakeStructured(TaskPlan(steps=["收尾"]))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))

    out = node(
        {**_plan_state(), "run_dirty": True, "pending_verification": True},
        None,
    )

    assert out["dirty"] is True
    # 已合并的编排补丁是源码改动，零改动护栏不能误报。
    assert out["file_dirty"] is True
    assert out["write_expected"] is True
    # pending 标志由 verify 消费，planner 不能顺手清掉。
    assert "pending_verification" not in out


def test_planner_preserves_file_dirty_across_replan() -> None:
    structured = _FakeStructured(TaskPlan(steps=["继续实现"]))
    node = _sync(
        make_planner_node(
            _FakeStructuredLLM(structured), max_steps=5, allow_write=True
        )
    )

    kept = node({**_plan_state(), "file_dirty": True}, None)
    assert kept["file_dirty"] is True

    fresh = node(_plan_state(), None)
    assert fresh["file_dirty"] is False


def test_planner_injects_the_worker_context() -> None:
    structured = _FakeStructured(TaskPlan(steps=["实现"]))
    node = _sync(
        make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False)
    )
    node(
        {
            "messages": [HumanMessage(content="改功能")],
            "worker_context": "[编排器汇总]\n入口在 main.py",
        },
        None,
    )
    system, user = structured.calls[-1][0], structured.calls[-1][-1]
    # worker 事实进系统提示，不混进用户请求，避免被当成新的用户指令。
    assert "入口在 main.py" in system.content
    assert "不要重复探索" in system.content
    assert "入口在 main.py" not in user.content


def test_planner_skips_llm_when_handoff_maps_directly() -> None:
    structured = _FakeStructured(TaskPlan(steps=["不应调用"]))
    node = _sync(
        make_planner_node(
            _FakeStructuredLLM(structured), max_steps=5, allow_write=True
        )
    )

    out = node(
        {
            **_plan_state(),
            "run_dirty": True,
            "pending_verification": True,
            "orchestration_handoff": {
                "tasks": [
                    {
                        "task_id": "t1",
                        "role": "implement",
                        "status": "failed",
                        "goal": "加折扣",
                        "merged": False,
                    },
                    {
                        "task_id": "t2",
                        "role": "explore",
                        "status": "success",
                        "goal": "定位",
                        "merged": False,
                    },
                ]
            },
        },
        None,
    )

    assert structured.calls == []
    assert out["plan"][0].startswith("修复编排任务 t1")
    assert out["plan_kinds"][0] == "implement"
    assert out["plan_kinds"][-1] == "verify"
    assert out["dirty"] is True


def test_planner_falls_back_when_handoff_is_incomplete() -> None:
    structured = _FakeStructured(TaskPlan(steps=["模型计划"]))
    node = _sync(
        make_planner_node(
            _FakeStructuredLLM(structured), max_steps=5, allow_write=False
        )
    )

    out = node(
        {
            **_plan_state(),
            "orchestration_handoff": {
                "tasks": [
                    {
                        "task_id": "t1",
                        "role": "mystery",
                        "status": "success",
                    }
                ]
            },
        },
        None,
    )

    assert out["plan"] == ["模型计划"]
    assert structured.calls


def test_respond_puts_constraints_in_the_first_prompt() -> None:
    llm = _ScriptedLLM(["初版答案", "扩写后的答案"])
    node = _sync(make_respond_node(llm, max_repair_rounds=0))

    node(
        {
            "messages": [
                HumanMessage(content="请用 3 段回答这个问题")
            ]
        },
        None,
    )

    first_instruction = llm.calls[0][-1]
    assert "至少 3 段" in str(first_instruction.content)


def test_act_injects_memories_only_on_the_first_round() -> None:
    first = _FakeLLM()
    _sync(make_act_node(first, max_tool_rounds=5))(
        {
            "messages": [HumanMessage(content="hi")],
            "memories": ["项目事实"],
            "tool_rounds": 0,
        },
        None,
    )
    assert "项目事实" in first.seen[0].content

    later = _FakeLLM()
    _sync(make_act_node(later, max_tool_rounds=5))(
        {
            "messages": [HumanMessage(content="hi")],
            "memories": ["项目事实"],
            "tool_rounds": 1,
        },
        None,
    )
    assert "项目事实" not in later.seen[0].content


def test_act_injects_a_working_set() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5))(
        {
            "messages": [HumanMessage(content="hi")],
            "plan": ["实现折扣"],
            "step_idx": 0,
            "stale_paths": ["app/a.py"],
            "verification": {
                "issues": [
                    {"location": "app/b.py:1", "message": "测试失败"}
                ]
            },
        },
        None,
    )

    system = llm.seen[0].content
    assert "当前工作集" in system
    assert "已改文件" in system
    assert "app/a.py" in system
    assert "app/b.py:1" in system
    assert "本步完成标准：实现折扣" in system


def test_respond_does_not_repeat_long_term_memories() -> None:
    llm = _ScriptedLLM(["答案"])
    node = _sync(make_respond_node(llm, max_repair_rounds=0))

    node(
        {
            "messages": [HumanMessage(content="解释一下")],
            "memories": ["项目事实"],
        },
        None,
    )

    assert "项目事实" not in llm.calls[0][0].content


def test_planner_caps_worker_context_to_its_budget() -> None:
    structured = _FakeStructured(TaskPlan(steps=["实现"]))
    node = _sync(
        make_planner_node(
            _FakeStructuredLLM(structured),
            max_steps=5,
            allow_write=False,
            context_budget=ContextBudget(max_chars=100),
        )
    )
    node(
        {
            "messages": [HumanMessage(content="改功能")],
            "worker_context": "y" * 1_000,
        },
        None,
    )

    system = structured.calls[-1][0]
    assert "y" * 100 in system.content
    assert "y" * 101 not in system.content


def test_act_omits_context_summary_when_nothing_was_trimmed() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5))(
        {"messages": [HumanMessage(content="hi")]},
        None,
    )

    system = llm.seen[0]
    assert "较早上下文摘要" not in system.content


def test_act_injects_context_summary_only_after_trimming() -> None:
    llm = _FakeLLM()
    budget = ContextBudget(max_chars=2_000, keep_recent=2, tool_chars=100)
    _sync(make_act_node(llm, max_tool_rounds=5, budget=budget))(
        {
            "messages": [
                HumanMessage(content="查一下"),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "file_read",
                            "args": {"path": "a.py"},
                            "id": "c1",
                        }
                    ],
                ),
                ToolMessage(content="x" * 5_000, tool_call_id="c1"),
            ]
        },
        None,
    )

    system = llm.seen[0]
    assert "较早上下文摘要" in system.content


def test_act_injects_the_worker_context() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5))(
        {
            "messages": [HumanMessage(content="实现")],
            "worker_context": "[编排器汇总]\n入口在 main.py",
        },
        None,
    )
    assert "入口在 main.py" in llm.seen[0].content


def test_planner_preserves_step_kinds() -> None:
    structured = _FakeStructured(
        TaskPlan(
            steps=[
                PlanStepModel(text="读代码", kind="explore"),
                PlanStepModel(text="加函数", kind="implement"),
                PlanStepModel(text="跑测试", kind="verify"),
            ]
        )
    )
    out = _sync(
        make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False)
    )(_plan_state(), None)

    assert out["plan"] == ["读代码", "加函数", "跑测试"]
    assert out["plan_kinds"] == ["explore", "implement", "verify"]
    assert out["write_expected"] is True


def test_planner_asks_with_pydantic_schema() -> None:
    structured = _FakeStructured(TaskPlan(steps=["一步"]))
    llm = _FakeStructuredLLM(structured)
    _sync(make_planner_node(llm, max_steps=5, allow_write=False))(_plan_state(), None)
    assert llm.schema is TaskPlan


def test_planner_retries_structured_output() -> None:
    structured = _FakeStructured(TaskPlan(steps=["一步"]))
    _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))
    assert structured.retry_kwargs.get("stop_after_attempt") == 3


def test_planner_caps_step_count() -> None:
    structured = _FakeStructured(TaskPlan(steps=[f"步骤{i}" for i in range(20)]))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=3, allow_write=False))
    assert len(node(_plan_state(), None)["plan"]) == 3


def test_planner_strips_blank_steps() -> None:
    structured = _FakeStructured(TaskPlan(steps=["  有效  ", "", "   ", "另一个"]))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))
    assert node(_plan_state(), None)["plan"] == ["有效", "另一个"]


def test_planner_falls_back_when_model_returns_nothing() -> None:
    structured = _FakeStructured(TaskPlan(steps=[]))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))
    out = node(_plan_state("把除法加上"), None)
    assert out["plan"] == ["把除法加上"]
    # 降级计划不知道类型：unknown 保留原有的宽松路由
    assert out["plan_kinds"] == ["unknown"]
    # 合法 JSON 但 steps 为空，同样是「没规划出来」
    assert out["plan_degraded"] is True


def test_planner_falls_back_when_structured_output_keeps_failing() -> None:
    """规划失败不能拖垮整张图 —— 降级成「整个请求当一步」。"""
    structured = _FakeStructured(error=ValueError("模型给不出合法 JSON"))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))

    out = node(_plan_state("重构 parser"), None)
    assert out["plan"] == ["重构 parser"]
    assert out["plan_kinds"] == ["unknown"]
    assert out["plan_degraded"] is True


def test_planner_does_not_mark_a_real_plan_as_degraded() -> None:
    """正常规划必须写 False —— 否则上一轮的降级标记会串到这一轮。

    只写 True 不写 False 的话，一次降级之后所有后续运行都会被误报成降级。
    """
    structured = _FakeStructured(TaskPlan(steps=["读代码", "加函数"]))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))
    assert node(_plan_state(), None)["plan_degraded"] is False


def test_planner_clears_both_replan_budgets() -> None:
    """两个重规划额度都是任务级的，开局必须一起归零。"""
    structured = _FakeStructured(TaskPlan(steps=["一步"]))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))
    out = node(_plan_state(), None)
    assert out["replan_count"] == 0
    assert out["tweak_count"] == 0


def test_planner_fallback_survives_empty_request() -> None:
    structured = _FakeStructured(error=RuntimeError("boom"))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))
    out = node({"messages": []}, None)
    assert out["plan"] == ["完成用户请求"]


def test_planner_prompt_mentions_write_permission() -> None:
    structured = _FakeStructured(TaskPlan(steps=["一步"]))
    node = _sync(make_planner_node(
        _FakeStructuredLLM(structured), max_steps=5, allow_write=True
    ))
    node(_plan_state(), None)
    assert "允许修改文件" in structured.calls[0][0].content


def test_planner_prompt_states_readonly_restriction() -> None:
    structured = _FakeStructured(TaskPlan(steps=["一步"]))
    node = _sync(make_planner_node(
        _FakeStructuredLLM(structured), max_steps=5, allow_write=False
    ))
    node(_plan_state(), None)
    assert "只读权限" in structured.calls[0][0].content


def test_planner_sends_the_latest_human_message() -> None:
    """多轮会话里取最后一条，不能取第一条。"""
    structured = _FakeStructured(TaskPlan(steps=["一步"]))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))
    node(
        {
            "messages": [
                HumanMessage(content="第一轮的问题"),
                AIMessage(content="第一轮的回答"),
                HumanMessage(content="第二轮的问题"),
            ]
        },
        None,
    )
    assert "第二轮的问题" in structured.calls[0][-1].content


# ---------------- respond ----------------

def _respond_state(**extra) -> dict:
    # 默认无源码改动；需要模拟“确实写了文件”的用例显式传 file_dirty=True。
    return {
        "messages": [HumanMessage(content="干活"), AIMessage(content="干完了")],
        "file_dirty": False,
        **extra,
    }


def test_planner_injects_long_term_memory() -> None:
    structured = _FakeStructured(TaskPlan(steps=["一步"]))
    llm = _FakeStructuredLLM(structured)
    node = _sync(make_planner_node(llm, max_steps=5, allow_write=False))

    node(
        {**_plan_state(), "memories": ["本仓库用 pytest 跑测试"]},
        None,
    )

    system = structured.calls[0][0].content
    assert "本仓库用 pytest 跑测试" in system
    assert "长期记忆" in system


def test_respond_does_not_inject_long_term_memory() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(
        _respond_state(memories=["本仓库用 pytest 跑测试"]),
        None,
    )

    system = llm.seen[0].content
    # 长期记忆只在 planner / 首次 act 注入；收尾不重复携带。
    assert "本仓库用 pytest 跑测试" not in system
    assert "长期记忆" not in system


def test_respond_goes_through_the_async_llm_api() -> None:
    """respond 是收尾那一次调用，往往最长 —— 必须可取消（走 ainvoke）。"""
    llm = _AsyncOnlyLLM()
    out = _sync(make_respond_node(llm))(_respond_state(), None)

    assert llm.calls == 1
    assert out["messages"][0].content == "答复"


def test_planner_goes_through_the_async_llm_api() -> None:
    """planner 同理：它是每次运行的第一件事，取消不了同样难受。"""
    llm = _AsyncOnlyLLM(TaskPlan(steps=["一步"]))
    out = _sync(make_planner_node(llm, max_steps=5, allow_write=False))(_plan_state(), None)

    assert llm.calls == 1
    assert out["plan"] == ["一步"]


def test_respond_returns_model_reply() -> None:
    llm = _FakeLLM("最终答复")
    out = _sync(make_respond_node(llm))(_respond_state(), None)
    assert out["messages"][0].content == "最终答复"


def test_respond_returns_grounding_evidence_increment() -> None:
    """答复里的引用计数作为状态增量返回，供 runtime 写指标。"""
    llm = _FakeLLM("见 src/missing.py:12 与 app/a.py:3")
    out = _sync(make_respond_node(llm))(_respond_state(), None)

    assert out["grounding_evidence"] == {"total": 2, "unverified": 2}


def test_respond_passes_through_single_step_qa_without_llm() -> None:
    """纯问答的答案已经在 act 里生成，收尾再总结只会得到一段摘要。"""
    llm = _FakeLLM("不应调用")
    out = _sync(make_respond_node(llm))(
        {
            "messages": [
                HumanMessage(content="解释 FastAPI 的请求生命周期"),
                AIMessage(content="第一段完整答案。"),
            ],
            "plan": ["解释 FastAPI 的请求生命周期"],
            "plan_kinds": ["explore"],
            "step_idx": 0,
            "dirty": False,
            "run_dirty": False,
        },
        None,
    )

    assert llm.seen == []
    assert out["messages"][0].content == "第一段完整答案。"
    assert out["run_status"] == "finished"


def test_respond_passthrough_does_not_double_count_usage() -> None:
    """act 的用量已经计入 run 报表；透传同一条消息不能再加一次。"""
    llm = _FakeLLM("不应调用")
    original = AIMessage(
        content="完整答案。",
        id="act-answer",
        usage_metadata={
            "input_tokens": 100,
            "output_tokens": 50,
            "total_tokens": 150,
        },
    )
    out = _sync(make_respond_node(llm))(
        {
            "messages": [
                HumanMessage(content="解释一下"),
                original,
            ],
            "plan": ["解释一下"],
            "plan_kinds": ["explore"],
            "step_idx": 0,
            "dirty": False,
            "run_dirty": False,
        },
        None,
    )

    answer = out["messages"][0]
    assert answer.content == "完整答案。"
    assert answer.id == "act-answer"
    assert answer.usage_metadata is None


def test_respond_ignores_tool_calls_from_previous_runs() -> None:
    """checkpoint 里的历史工具调用不该把本轮问答误判成执行型任务。"""
    llm = _FakeLLM("不应调用")
    out = _sync(make_respond_node(llm))(
        {
            "messages": [
                HumanMessage(content="上一轮"),
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "file_read", "args": {"path": "a.py"}, "id": "c1"}
                    ],
                ),
                ToolMessage(content="x", tool_call_id="c1", name="file_read"),
                AIMessage(content="上一轮结果"),
                HumanMessage(content="解释 FastAPI"),
                AIMessage(content="本轮完整答案。"),
            ],
            "plan": ["解释 FastAPI"],
            "plan_kinds": ["explore"],
            "step_idx": 0,
            "dirty": False,
            "run_dirty": False,
        },
        None,
    )

    assert llm.seen == []
    assert out["messages"][0].content == "本轮完整答案。"


def test_respond_summarizes_when_the_run_used_tools() -> None:
    llm = _FakeLLM("汇总")
    out = _sync(make_respond_node(llm))(
        {
            "messages": [
                HumanMessage(content="看看 a.py"),
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "file_read", "args": {"path": "a.py"}, "id": "c1"}
                    ],
                ),
                ToolMessage(content="x", tool_call_id="c1", name="file_read"),
                AIMessage(content="读完了"),
            ],
            "plan": ["看看 a.py"],
            "plan_kinds": ["explore"],
            "step_idx": 0,
            "dirty": False,
            "run_dirty": False,
        },
        None,
    )

    assert llm.seen
    assert out["messages"][0].content == "汇总"


def test_respond_appends_the_instruction_last() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(), None)
    assert llm.seen[-1].content == RESPOND_ANSWER_INSTRUCTION


def _prompt_prefix(prompt: str) -> str:
    """提示词模板里的 {format_note} 会在运行时被替换。"""
    return prompt.split("{format_note}")[0]


def test_respond_uses_the_answer_prompt_for_read_only_runs() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(), None)

    system = llm.seen[0].content
    assert _prompt_prefix(RESPOND_ANSWER_PROMPT) in system
    assert _prompt_prefix(RESPOND_TASK_PROMPT) not in system


def test_respond_uses_the_task_prompt_when_files_changed() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(
        _respond_state(
            plan=["改一下"],
            plan_kinds=["implement"],
            dirty=True,
        ),
        None,
    )

    system = llm.seen[0].content
    assert _prompt_prefix(RESPOND_TASK_PROMPT) in system
    assert _prompt_prefix(RESPOND_ANSWER_PROMPT) not in system
    assert llm.seen[-1].content == RESPOND_TASK_INSTRUCTION


def test_respond_uses_the_task_prompt_after_verification_failure() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(
        _respond_state(
            plan=["跑测试"],
            plan_kinds=["verify"],
            verification={"status": "failed"},
        ),
        None,
    )

    assert _prompt_prefix(RESPOND_TASK_PROMPT) in llm.seen[0].content


def test_act_uses_plain_text_format_by_default() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5))(
        {
            "messages": [HumanMessage(content="解释一下")],
            "plan": ["解释一下"],
            "plan_kinds": ["explore"],
            "step_idx": 0,
        },
        None,
    )

    system = llm.seen[0].content
    assert PLAIN_TEXT_FORMAT_NOTE in system
    assert RICH_TEXT_FORMAT_NOTE not in system


def test_act_allows_markdown_when_rich_text_enabled() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5, rich_text=True))(
        {
            "messages": [HumanMessage(content="解释一下")],
            "plan": ["解释一下"],
            "plan_kinds": ["explore"],
            "step_idx": 0,
        },
        None,
    )

    system = llm.seen[0].content
    assert RICH_TEXT_FORMAT_NOTE in system
    assert PLAIN_TEXT_FORMAT_NOTE not in system


def test_respond_uses_plain_text_format_by_default() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(), None)

    system = llm.seen[0].content
    assert PLAIN_TEXT_FORMAT_NOTE in system
    assert RICH_TEXT_FORMAT_NOTE not in system


def test_respond_allows_markdown_when_rich_text_enabled() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm, rich_text=True))(_respond_state(), None)

    system = llm.seen[0].content
    assert RICH_TEXT_FORMAT_NOTE in system
    assert PLAIN_TEXT_FORMAT_NOTE not in system


def _qa_state(request: str, draft: str, **extra: Any) -> dict:
    return {
        "request": request,
        "messages": [HumanMessage(content=request), AIMessage(content=draft)],
        "plan": [request],
        "plan_kinds": ["explore"],
        "step_idx": 0,
        "dirty": False,
        "run_dirty": False,
        **extra,
    }


def test_respond_expands_pure_qa_when_hard_constraints_fail() -> None:
    request = "请用3段话解释 FastAPI，每段至少20个字。"
    expanded = "\n\n".join(["甲" * 30, "乙" * 30, "丙" * 30])
    llm = _ScriptedLLM([expanded])

    out = _sync(make_respond_node(llm))(
        _qa_state(request, "太短。"), None
    )

    assert len(llm.calls) == 1
    assert out["messages"][0].content == expanded
    assert out["messages"][0].usage_metadata is None


def test_respond_does_not_expand_when_constraints_are_met() -> None:
    request = "请用3段话解释 FastAPI，每段至少20个字。"
    draft = "\n\n".join(["甲" * 30, "乙" * 30, "丙" * 30])
    llm = _ScriptedLLM([])

    out = _sync(make_respond_node(llm))(
        _qa_state(request, draft), None
    )

    assert llm.calls == []
    assert out["messages"][0].content == draft


def test_respond_expands_at_most_once() -> None:
    request = "请用3段话解释 FastAPI，每段至少20个字。"
    llm = _ScriptedLLM(["仍然很短"])

    out = _sync(make_respond_node(llm))(
        _qa_state(request, "短"), None
    )

    assert len(llm.calls) == 1
    assert out["messages"][0].content == "仍然很短"


def test_respond_expands_tool_backed_answer_and_merges_usage() -> None:
    request = "请用3段话解释 FastAPI，每段至少20个字。"
    expanded = "\n\n".join(["甲" * 30, "乙" * 30, "丙" * 30])
    llm = _ScriptedLLM(
        ["短答案", expanded],
        usage=[
            {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
        ],
    )
    state = {
        "request": request,
        "messages": [
            HumanMessage(content=request),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "file_read", "args": {"path": "a.py"}, "id": "c1"}
                ],
            ),
            ToolMessage(content="x", tool_call_id="c1", name="file_read"),
            AIMessage(content="短答案"),
        ],
        "plan": [request],
        "plan_kinds": ["explore"],
        "step_idx": 0,
        "dirty": False,
        "run_dirty": False,
    }

    out = _sync(make_respond_node(llm))(state, None)

    assert len(llm.calls) == 2
    answer = out["messages"][0]
    assert answer.content == expanded
    assert answer.usage_metadata == {
        "input_tokens": 30,
        "output_tokens": 15,
        "total_tokens": 45,
    }


def test_respond_ignores_hard_constraints_for_task_mode() -> None:
    request = "请用3段话解释并修复 bug，每段至少20个字。"
    llm = _ScriptedLLM(["短"])

    out = _sync(make_respond_node(llm))(
        {
            "request": request,
            "messages": [HumanMessage(content=request), AIMessage(content="短")],
            "plan": ["改代码"],
            "plan_kinds": ["implement"],
            "step_idx": 0,
            "dirty": True,
            "run_dirty": True,
            "last_verification": {"status": "ok", "summary": "ok"},
        },
        None,
    )

    assert len(llm.calls) == 1
    assert out["messages"][0].content == "短"


def test_respond_routes_answer_mode_to_the_answer_model() -> None:
    main = _FakeLLM("主模型")
    strong = _FakeLLM("强模型")

    out = _sync(make_respond_node(main, answer_llm=strong))(
        _qa_state("解释一下 FastAPI", "草稿"), None
    )

    assert main.seen == []
    assert strong.seen
    assert out["messages"][0].content == "强模型"


def test_respond_keeps_the_main_model_for_task_mode() -> None:
    main = _FakeLLM("主模型")
    strong = _FakeLLM("强模型")

    out = _sync(make_respond_node(main, answer_llm=strong))(
        {
            "messages": [HumanMessage(content="改代码"), AIMessage(content="草稿")],
            "plan": ["改代码"],
            "plan_kinds": ["implement"],
            "dirty": True,
            "run_dirty": True,
            "last_verification": {"status": "ok", "summary": "ok"},
        },
        None,
    )

    assert strong.seen == []
    assert out["messages"][0].content == "主模型"


def test_act_adds_the_explanation_structure_note() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5))(
        {
            "request": "解释 FastAPI 的请求生命周期",
            "messages": [HumanMessage(content="解释 FastAPI 的请求生命周期")],
            "plan": ["解释 FastAPI 的请求生命周期"],
            "plan_kinds": ["explore"],
            "step_idx": 0,
        },
        None,
    )

    assert "一句话结论 → 分点说明机制" in llm.seen[0].content


def test_act_skips_the_structure_note_for_implement_steps() -> None:
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5))(
        {
            "request": "解释并修复 FastAPI 的请求生命周期",
            "messages": [HumanMessage(content="解释并修复 FastAPI 的请求生命周期")],
            "plan": ["修复"],
            "plan_kinds": ["implement"],
            "step_idx": 0,
        },
        None,
    )

    assert "一句话结论 → 分点说明机制" not in llm.seen[0].content


def test_respond_without_verification_has_plain_prompt() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(), None)
    assert VERIFICATION_FAILED_NOTE.split("{")[0].strip() not in llm.seen[0].content


def test_respond_reports_verification_failure() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(
        _respond_state(verification={
            "status": "failed", "command": "pytest -q",
            "issues": [{"location": "a.py:3", "message": "assert 1 == 2"}],
        }),
        None,
    )
    system = llm.seen[0].content
    assert "pytest -q" in system
    assert "a.py:3 assert 1 == 2" in system
    assert "不要声称已完成" in system


def test_respond_handles_failure_without_structured_issues() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(verification={"status": "failed"}), None)
    assert "无结构化信息" in llm.seen[0].content


def test_respond_does_not_flag_successful_verification() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(verification={"status": "ok"}), None)
    assert "不要声称已完成" not in llm.seen[0].content


def test_respond_escalates_when_repairs_are_exhausted() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm, max_repair_rounds=2))(
        _respond_state(verification={"status": "failed"}, retry=2), None
    )
    system = llm.seen[0].content
    assert REPAIRS_EXHAUSTED.split("{")[0].strip() in system
    assert "停止再试" in system


def test_respond_does_not_escalate_below_the_limit() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm, max_repair_rounds=3))(
        _respond_state(verification={"status": "failed"}, retry=1), None
    )
    assert "停止再试" not in llm.seen[0].content


def test_respond_caps_the_issue_list() -> None:
    llm = _FakeLLM()
    issues = [{"location": f"f{i}.py:1", "message": f"boom{i}"} for i in range(30)]
    _sync(make_respond_node(llm))(
        _respond_state(verification={"status": "failed", "issues": issues}), None
    )
    system = llm.seen[0].content
    assert "f9.py:1" in system
    assert "f10.py:1" not in system


def test_respond_flags_budget_exhaustion_without_changes() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(budget_exhausted=True, dirty=False), None)
    assert BUDGET_EXHAUSTED_NOTE in llm.seen[0].content


def test_respond_does_not_flag_budget_exhaustion_when_changes_were_made() -> None:
    """有改动时预算标记不代表没做成，不该制造噪音。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(budget_exhausted=True, dirty=True), None)
    assert BUDGET_EXHAUSTED_NOTE not in llm.seen[0].content


def test_respond_uses_the_run_level_verification_after_a_replan() -> None:
    """replan 清空 verification 后，收尾仍要看到最近一次真实失败。"""
    llm = _FakeLLM("任务已完成")
    out = _sync(make_respond_node(llm))(
        _respond_state(
            verification={},
            last_verification={
                "status": "failed",
                "command": "pytest -q",
                "summary": "3 failed",
            },
        ),
        None,
    )

    assert "3 failed" in llm.seen[0].content
    answer = out["messages"][0].content
    assert "系统提示" in answer
    assert "不能视为任务已完成" in answer


def test_respond_does_not_append_a_warning_when_the_last_verification_passed() -> None:
    llm = _FakeLLM("完成")
    out = _sync(make_respond_node(llm))(
        _respond_state(last_verification={"status": "ok", "summary": "5 passed"}),
        None,
    )
    assert "系统提示" not in out["messages"][0].content


def test_respond_warns_when_a_multistep_run_made_no_changes() -> None:
    """委派探索把读做完了、主 agent 一步没写，收尾不能让它编造完成。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(
        _respond_state(plan=["探索", "实现"], run_dirty=False), None
    )
    assert NO_CHANGES_NOTE in llm.seen[0].content


def test_respond_does_not_warn_no_changes_when_something_was_written() -> None:
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(
        _respond_state(plan=["探索", "实现"], run_dirty=True, file_dirty=True),
        None,
    )
    assert NO_CHANGES_NOTE not in llm.seen[0].content


def test_respond_warns_when_only_shell_changed_the_workspace() -> None:
    """pytest/清缓存也会让 run_dirty 变真，但源码一行没改 —— 仍要提示。"""
    llm = _FakeLLM()
    out = _sync(make_respond_node(llm))(
        _respond_state(plan=["探索", "实现"], run_dirty=True, file_dirty=False),
        None,
    )
    assert NO_CHANGES_NOTE in llm.seen[0].content
    # shell 改动仍需要验证提示；两个护栏不互斥。
    assert VERIFICATION_MISSING_NOTE in llm.seen[0].content
    # 即使用户看到的模型答复声称完成，末尾也要有确定性反证。
    assert NO_CHANGES_SUFFIX in out["messages"][0].content


def test_respond_warns_when_dirty_without_any_verification() -> None:
    """多步任务可能在最后一步之前就收尾，整轮从未跑过验证。"""
    llm = _FakeLLM("完成")
    out = _sync(make_respond_node(llm))(
        _respond_state(
            plan=["实现"],
            plan_kinds=["implement"],
            run_dirty=True,
        ),
        None,
    )

    assert VERIFICATION_MISSING_NOTE in llm.seen[0].content
    answer = out["messages"][0].content
    assert "没有执行自动验证" in answer
    assert "不能视为已验证" in answer


def test_respond_does_not_warn_when_a_verification_exists() -> None:
    llm = _FakeLLM("完成")
    out = _sync(make_respond_node(llm))(
        _respond_state(
            run_dirty=True,
            last_verification={"status": "ok", "summary": "1 passed"},
        ),
        None,
    )

    assert VERIFICATION_MISSING_NOTE not in llm.seen[0].content
    assert "没有执行自动验证" not in out["messages"][0].content


def test_respond_marks_the_disabled_verification_case() -> None:
    llm = _FakeLLM("完成")
    out = _sync(make_respond_node(llm, verify_enabled=False))(
        _respond_state(
            plan=["实现"],
            plan_kinds=["implement"],
            run_dirty=True,
        ),
        None,
    )

    assert VERIFICATION_DISABLED_NOTE in llm.seen[0].content
    assert "自动验证已关闭" in out["messages"][0].content


@pytest.mark.parametrize("retry", [0, 1, 3])
def test_respond_never_loses_the_failure_note(retry: int) -> None:
    """无论重试到第几次，验证失败这件事都必须出现在提示里。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm, max_repair_rounds=3))(
        _respond_state(verification={"status": "failed"}, retry=retry), None
    )
    assert "失败了" in llm.seen[0].content


# ---------------- context-length 400 降档 ----------------


class _ContextBoomLLM:
    """第一次调用返回 context-length 400，之后正常。"""

    def __init__(self) -> None:
        self.seen: list[Any] = []

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        self.seen.append(messages)
        if len(self.seen) == 1:
            raise RuntimeError("Error code: 400 - context_length_exceeded")
        return AIMessage(content="ok")


def _big_history() -> list[Any]:
    return [
        HumanMessage(content="干活"),
        AIMessage(
            content="",
            tool_calls=[{"name": "file_read", "args": {"path": "a.py"}, "id": "c1"}],
        ),
        ToolMessage(content="x" * 5_000, tool_call_id="c1", name="file_read"),
    ]


def _seen_chars(messages: list[Any]) -> int:
    return sum(len(str(getattr(m, "content", ""))) for m in messages)


def test_act_retries_with_tighter_budget_on_context_400() -> None:
    llm = _ContextBoomLLM()
    budget = ContextBudget(max_chars=6_000, keep_recent=12, tool_chars=100)
    out = _sync(make_act_node(llm, max_tool_rounds=5, budget=budget))(
        {
            "messages": _big_history(),
            "plan": ["干活"],
            "plan_kinds": ["implement"],
            "step_idx": 0,
            "tool_rounds": 0,
        },
        None,
    )

    assert out["messages"][0].content == "ok"
    assert len(llm.seen) == 2
    # 第二次请求必须比第一次更小 —— 否则「降档」只是重发同一个超长请求
    assert _seen_chars(llm.seen[1]) < _seen_chars(llm.seen[0])
    assert out["context_trim"]["after_chars"] <= 600


def test_respond_retries_with_tighter_budget_on_context_400() -> None:
    llm = _ContextBoomLLM()
    budget = ContextBudget(max_chars=6_000, keep_recent=12, tool_chars=100)
    out = _sync(make_respond_node(llm, budget=budget))(
        {"messages": _big_history(), "plan": ["干活"]}, None
    )

    assert out["messages"][0].content == "ok"
    assert len(llm.seen) == 2
    assert _seen_chars(llm.seen[1]) < _seen_chars(llm.seen[0])
    assert out["context_trim"]["after_chars"] <= 600
