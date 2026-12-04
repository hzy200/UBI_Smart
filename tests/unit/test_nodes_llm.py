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
        """保存固定结果/异常并初始化调用记录。"""
        self.result = result
        self.error = error
        self.calls: list[Any] = []

    def with_retry(self, **kwargs: Any) -> _FakeStructured:
        """记录重试参数并返回自身。"""
        self.retry_kwargs = kwargs
        return self

    def invoke(self, messages: Any, config: Any = None) -> Any:
        """记录消息；有异常则抛出，否则返回结果。"""
        self.calls.append(messages)
        if self.error is not None:
            raise self.error
        return self.result

    async def ainvoke(self, messages: Any, config: Any = None) -> Any:
        """转调同步 invoke。"""
        return self.invoke(messages, config)


class _FakeStructuredLLM:
    """可注入结构化输出桩的 LLM 替身。"""

    def __init__(self, structured: _FakeStructured) -> None:
        """保存结构化输出桩。"""
        self._structured = structured

    def with_structured_output(self, schema: Any, **_kwargs: Any) -> _FakeStructured:
        """记录 schema 并返回结构化输出桩。"""
        # **_kwargs 吃掉 method=... ：planner 走的是 with_json_output()
        self.schema = schema
        return self._structured


class _FakeLLM:
    """记录最后一次消息并返回固定答复的 LLM 替身。"""

    def __init__(self, reply: str = "答复") -> None:
        """保存答复并初始化消息记录。"""
        self.reply = reply
        self.seen: list[Any] = []

    def invoke(self, messages: Any, config: Any = None) -> AIMessage:
        """记录消息并返回 AIMessage 答复。"""
        self.seen = messages
        return AIMessage(content=self.reply)

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        """转调同步 invoke。"""
        return self.invoke(messages, config)


class _ScriptedLLM:
    """按顺序返回预设答复，并记录每次调用的消息。"""

    def __init__(
        self,
        replies: list[str],
        usage: list[dict[str, int] | None] | None = None,
    ) -> None:
        """保存答复与用量队列并初始化调用记录。"""
        self.replies = list(replies)
        self.usage = list(usage or [])
        self.calls: list[Any] = []

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        """按序弹出答复与用量，队列空时兜底。"""
        self.calls.append(messages)
        content = self.replies.pop(0) if self.replies else "兜底"
        usage_metadata = self.usage.pop(0) if self.usage else None
        return AIMessage(content=content, usage_metadata=usage_metadata)


class _AsyncOnlyLLM:
    """只实现 `ainvoke`：一旦节点退回同步调用，这里立刻炸。"""

    def __init__(self, reply: Any = None) -> None:
        """保存默认答复并初始化调用计数。"""
        self.reply = reply if reply is not None else AIMessage(content="答复")
        self.calls = 0

    def invoke(self, *args, **kwargs):  # noqa: ANN002, ANN003
        """同步调用直接失败，防止节点退回同步 API。"""
        raise AssertionError("不该走同步 invoke —— 那样 Ctrl-C 取消不了")

    def with_structured_output(self, schema: Any, **_kwargs: Any) -> _AsyncOnlyLLM:
        """记录 schema 并返回自身。"""
        self.schema = schema
        return self

    def with_retry(self, **_kwargs: Any) -> _AsyncOnlyLLM:
        """返回自身以保持链式接口。"""
        return self

    async def ainvoke(self, messages: Any, config: Any = None) -> Any:
        """计数并返回预设答复。"""
        self.calls += 1
        return self.reply


def _sync(node):  # noqa: ANN001
    """planner / respond 是 async 节点（走 ainvoke 才能取消），单测里同步驱动。"""
    def wrapper(state, config=None):
        """同步驱动异步节点。"""
        return asyncio.run(node(state, config))
    return wrapper


# ---------------- act 的委派提示 ----------------

def _delegate_state(**extra) -> dict:
    """构造探索/实现两步的 act 状态，可追加字段。"""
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
        """保存失败次数与答复并初始化调用计数。"""
        super().__init__(reply)
        self.failures = failures
        self.calls = 0

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        """前几次抛超时，之后正常返回。"""
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError("timed out")
        return self.invoke(messages, config)


def test_act_uses_qa_model_for_single_step_qa() -> None:
    """单步问答走独立的 qa 模型，常规主模型不被调用。"""
    main = _FakeLLM("main")
    qa = _FakeLLM("qa")

    out = _sync(
        make_act_node(main, max_tool_rounds=5, qa_llm=qa)
    )(
        _delegate_state(plan=["解释折扣逻辑"], plan_kinds=["explore"]),
        None,
    )

    assert qa.seen
    assert main.seen == []
    assert out["messages"][-1].content == "qa"


def test_act_retries_a_transient_llm_error() -> None:
    """瞬时错误被重试一次后成功，并记录 transient_retries 计数。"""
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
    """错误持续时按 retry_attempts 收手上抛，不会无限重试。"""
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
    """respond 节点收尾时把 run_status 置为 finished。"""
    out = _sync(make_respond_node(_FakeLLM()))(
        {"messages": [HumanMessage(content="hi")], "plan": ["一步"]},
        None,
    )
    assert out["run_status"] == "finished"


def test_act_injects_the_delegation_budget() -> None:
    """允许委派时，系统提示注入带预算上限的委派说明。"""
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5, delegate_enabled=True))(
        _delegate_state(), None
    )
    assert DELEGATION_NOTE.format(max_calls=2) in llm.seen[0].content


def test_act_disables_delegation_for_small_repos() -> None:
    """小仓库（delegation_allowed=False）注入「已禁用委派」说明。"""
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5, delegate_enabled=True))(
        _delegate_state(delegation_allowed=False), None
    )
    assert DELEGATION_NOTE_DISABLED in llm.seen[0].content


def test_act_disables_delegation_outside_an_explore_step() -> None:
    """非探索步骤禁用委派，避免实现/验证阶段把上下文拆出去。"""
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
    """统计调用次数、可强制抛错的 LLM 替身。"""

    def __init__(self, reply: str = "答复", *, raises: bool = False) -> None:
        """保存答复、计数与抛错开关。"""
        super().__init__(reply)
        self.calls = 0
        self.raises = raises

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        """累计调用次数，按开关抛错或返回答复。"""
        self.calls += 1
        if self.raises:
            raise RuntimeError("forced tool_choice unsupported")
        return await super().ainvoke(messages, config)


def test_nudged_implement_step_forces_one_tool_call() -> None:
    """被提示「空步骤」的实现步用强制工具调用的模型，普通模型不被调用。"""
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
    """只在第一轮强制工具调用；已有工具轮次后回落到普通模型。"""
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
    """提供方不支持强制工具选择时，降级用普通模型再调一次。"""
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
    """空实现步的提示要求先读目标文件再编辑。"""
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
    """构造只含用户请求的 planner 状态。"""
    return {"messages": [HumanMessage(content=prompt)]}


def test_planner_surfaces_ambiguities_and_stops_before_execution() -> None:
    """planner 报出阻断性歧义时写入 contract_unknowns，且不算规划降级。"""
    structured = _FakeStructured(
        TaskPlan(steps=[], ambiguities=["折扣按原价还是折后价计算？"])
    )
    node = _sync(
        make_planner_node(
            _FakeStructuredLLM(structured), max_steps=5, allow_write=False
        )
    )

    out = node(_plan_state("修复折扣逻辑"), None)

    assert out["contract_unknowns"] == ["折扣按原价还是折后价计算？"]
    assert out["plan_degraded"] is False
    # 空 steps 仍保留原始请求作为占位计划，但路由会先澄清、不执行。
    assert out["plan"] == ["修复折扣逻辑"]


def test_planner_uses_model_steps() -> None:
    """planner 采用模型给出的步骤，并初始化 step_idx/retry/dirty 等状态。"""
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
    assert out["code_dirty"] is True
    assert out["write_expected"] is True
    # pending 标志由 verify 消费，planner 不能顺手清掉。
    assert "pending_verification" not in out


def test_planner_preserves_file_dirty_across_replan() -> None:
    """重规划时保留 file_dirty/code_dirty/require_code_write，避免状态被清掉。"""
    structured = _FakeStructured(TaskPlan(steps=["继续实现"]))
    node = _sync(
        make_planner_node(
            _FakeStructuredLLM(structured), max_steps=5, allow_write=True
        )
    )

    kept = node({**_plan_state(), "file_dirty": True}, None)
    assert kept["file_dirty"] is True

    code_kept = node({**_plan_state(), "code_dirty": True}, None)
    assert code_kept["code_dirty"] is True

    gate_kept = node({**_plan_state(), "require_code_write": True}, None)
    assert gate_kept["require_code_write"] is True

    fresh = node(_plan_state(), None)
    assert fresh["file_dirty"] is False
    assert fresh["code_dirty"] is False
    assert fresh["require_code_write"] is False


def test_planner_injects_the_worker_context() -> None:
    """编排汇总进系统提示、不进用户消息，防止被当作新的用户指令。"""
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
    """编排交接能直接映射成修复/验证计划时，跳过模型调用并保留 dirty。"""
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
    """交接信息不完整（未知角色）时退回正常模型规划。"""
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
    """用户硬约束（如「至少 3 段」）要出现在首次提示里，而不是事后补救。"""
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
    """长期记忆只在首轮工具循环注入，后续轮次不重复携带以省上下文。"""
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
    """系统提示带上当前工作集：已改文件、验证问题位置与本步完成标准。"""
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
    """收尾回复不重复注入长期记忆（planner/act 已经用过了）。"""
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
    """worker_context 注入时被截断到 context_budget 的字符上限。"""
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
    """未发生上下文裁剪时不注入「较早上下文摘要」，避免无意义内容。"""
    llm = _FakeLLM()
    _sync(make_act_node(llm, max_tool_rounds=5))(
        {"messages": [HumanMessage(content="hi")]},
        None,
    )

    system = llm.seen[0]
    assert "较早上下文摘要" not in system.content


def test_act_injects_context_summary_only_after_trimming() -> None:
    """超长工具输出被裁剪后，才注入「较早上下文摘要」弥补丢掉的细节。"""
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
    """act 把编排汇总注入系统提示，供执行步参考。"""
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
    """保留每个步骤的 kind，并提供 write_expected；但规划本身不算源码改动。"""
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
    # 只是规划出实现步，还没有实际源码改动。
    assert out["code_dirty"] is False


def test_planner_asks_with_pydantic_schema() -> None:
    """planner 用 TaskPlan 作为结构化输出 schema。"""
    structured = _FakeStructured(TaskPlan(steps=["一步"]))
    llm = _FakeStructuredLLM(structured)
    _sync(make_planner_node(llm, max_steps=5, allow_write=False))(_plan_state(), None)
    assert llm.schema is TaskPlan


def test_planner_retries_structured_output() -> None:
    """结构化输出配置了最多 3 次尝试的重试。"""
    structured = _FakeStructured(TaskPlan(steps=["一步"]))
    _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))
    assert structured.retry_kwargs.get("stop_after_attempt") == 3


def test_planner_caps_step_count() -> None:
    """模型给出的步骤多于 max_steps 时截断到上限。"""
    structured = _FakeStructured(TaskPlan(steps=[f"步骤{i}" for i in range(20)]))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=3, allow_write=False))
    assert len(node(_plan_state(), None)["plan"]) == 3


def test_planner_strips_blank_steps() -> None:
    """空白步骤被丢弃、有效步骤去首尾空格。"""
    structured = _FakeStructured(TaskPlan(steps=["  有效  ", "", "   ", "另一个"]))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))
    assert node(_plan_state(), None)["plan"] == ["有效", "另一个"]


def test_planner_falls_back_when_model_returns_nothing() -> None:
    """合法 JSON 但 steps 为空同样视为「没规划出来」，降级为整个请求当一步。"""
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
    """即便没有用户消息，降级也给出一个兜底步骤，保证图能继续。"""
    structured = _FakeStructured(error=RuntimeError("boom"))
    node = _sync(make_planner_node(_FakeStructuredLLM(structured), max_steps=5, allow_write=False))
    out = node({"messages": []}, None)
    assert out["plan"] == ["完成用户请求"]


def test_planner_prompt_mentions_write_permission() -> None:
    """允许写时，规划提示明确说明「允许修改文件」。"""
    structured = _FakeStructured(TaskPlan(steps=["一步"]))
    node = _sync(make_planner_node(
        _FakeStructuredLLM(structured), max_steps=5, allow_write=True
    ))
    node(_plan_state(), None)
    assert "允许修改文件" in structured.calls[0][0].content


def test_planner_prompt_states_readonly_restriction() -> None:
    """只读模式时，规划提示声明「只读权限」，规划不越界写文件。"""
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
    """构造默认无改动的 respond 状态，可追加字段。"""
    # 默认无源码改动；需要模拟“确实写了文件”的用例显式传 file_dirty=True。
    return {
        "messages": [HumanMessage(content="干活"), AIMessage(content="干完了")],
        "file_dirty": False,
        **extra,
    }


def test_planner_injects_long_term_memory() -> None:
    """planner 的系统提示注入长期记忆，并带「长期记忆」小节标题。"""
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
    """respond 不注入长期记忆，收尾不该重复携带。"""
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
    """respond 把模型回复写回消息列表首项。"""
    llm = _FakeLLM("最终答复")
    out = _sync(make_respond_node(llm))(_respond_state(), None)
    assert out["messages"][0].content == "最终答复"


def test_respond_returns_grounding_evidence_increment() -> None:
    """答复里的引用计数作为状态增量返回，供 runtime 写指标。"""
    llm = _FakeLLM("见 src/missing.py:12 与 app/a.py:3")
    out = _sync(make_respond_node(llm))(_respond_state(), None)

    assert out["grounding_evidence"] == {"total": 2, "unverified": 2}


def test_respond_strict_grounding_rewrites_once() -> None:
    """严格引用模式下一旦发现未验证引用，只重写一次并记录 rewritten=1。"""
    llm = _ScriptedLLM(["见 src/missing.py:1", "修订后的答复"])
    out = _sync(make_respond_node(llm, strict_grounding=True))(
        _respond_state(plan=["a", "b"], step_idx=1, dirty=True),
        None,
    )

    assert out["messages"][0].content.startswith("修订后的答复")
    assert out["grounding_evidence"]["rewritten"] == 1
    assert len(llm.calls) == 2


def test_respond_marks_degraded_plan_in_answer() -> None:
    """规划降级是用户可见事实，收尾答复必须带确定性提示。"""
    llm = _FakeLLM("答复")
    out = _sync(make_respond_node(llm))(
        _respond_state(
            plan=["完成用户请求"],
            plan_degraded=True,
            dirty=True,
        ),
        None,
    )

    content = out["messages"][0].content
    assert "降级为单步执行" in content


def test_respond_judge_appends_unsupported_note() -> None:
    """答案 judge 发现不支持的结论时，追加「语义核对」提示并回传明细。"""
    from ubismart.graph.answer_checks import AnswerSupport

    class _JudgeLLM:
        """先返回答复、结构化输出固定不支持的 judge 桩。"""

        def __init__(self) -> None:
            """初始化调用计数。"""
            self.calls = 0

        async def ainvoke(self, messages, config=None):  # noqa: ANN001
            """累计调用次数并返回固定答复。"""
            self.calls += 1
            return AIMessage(content="答复")

        def with_structured_output(self, schema, **kwargs):  # noqa: ANN001
            """返回预置不支持结论的结构化输出桩。"""
            return _FakeStructured(AnswerSupport(unsupported=["编造的结论"]))

    llm = _JudgeLLM()
    out = _sync(make_respond_node(llm, answer_judge_enabled=True))(
        _respond_state(
            plan=["a", "b"],
            step_idx=1,
            dirty=True,
            messages=[
                HumanMessage(content="干活"),
                ToolMessage(content="真实证据", tool_call_id="c1"),
            ],
        ),
        None,
    )

    assert "语义核对" in out["messages"][0].content
    assert out["grounding_judge"]["unsupported"] == ["编造的结论"]


def test_respond_judge_uses_configured_judge_model() -> None:
    """配置了独立 judge 模型时，核对走它而不是答复模型。"""
    from ubismart.graph.answer_checks import AnswerSupport

    structured = _FakeStructured(
        AnswerSupport(contradicted=["与证据矛盾"])
    )
    judge = _FakeStructuredLLM(structured)
    main = _FakeLLM("答复")

    out = _sync(
        make_respond_node(
            main,
            answer_judge_enabled=True,
            answer_judge_llm=judge,
        )
    )(
        _respond_state(
            plan=["a", "b"],
            step_idx=1,
            dirty=True,
            messages=[
                HumanMessage(content="干活"),
                ToolMessage(content="真实证据", tool_call_id="c1"),
            ],
        ),
        None,
    )

    assert structured.calls
    assert "与证据矛盾" in out["messages"][0].content
    assert out["grounding_judge"]["contradicted"] == ["与证据矛盾"]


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
    """本轮用过工具时走收尾摘要，而不是透传 act 的原始答案。"""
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
    """答复指令作为最后一条消息追加，确保模型收尾时优先遵循。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(), None)
    assert llm.seen[-1].content == RESPOND_ANSWER_INSTRUCTION


def _prompt_prefix(prompt: str) -> str:
    """提示词模板里的 {format_note} 会在运行时被替换。"""
    return prompt.split("{format_note}")[0]


def test_respond_uses_the_answer_prompt_for_read_only_runs() -> None:
    """只读运行收尾用「作答」提示，而不是「任务汇报」提示。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(), None)

    system = llm.seen[0].content
    assert _prompt_prefix(RESPOND_ANSWER_PROMPT) in system
    assert _prompt_prefix(RESPOND_TASK_PROMPT) not in system


def test_respond_uses_the_task_prompt_when_files_changed() -> None:
    """有文件改动时切换到「任务汇报」提示与对应指令。"""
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
    """验证失败属于任务型收尾，同样使用「任务汇报」提示。"""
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
    """未开启富文本时，act 注入纯文本格式说明，不注入 Markdown 说明。"""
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
    """开启富文本时改为注入 Markdown 格式说明。"""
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
    """respond 默认使用纯文本格式说明。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(), None)

    system = llm.seen[0].content
    assert PLAIN_TEXT_FORMAT_NOTE in system
    assert RICH_TEXT_FORMAT_NOTE not in system


def test_respond_allows_markdown_when_rich_text_enabled() -> None:
    """开启富文本时 respond 改为注入 Markdown 说明。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm, rich_text=True))(_respond_state(), None)

    system = llm.seen[0].content
    assert RICH_TEXT_FORMAT_NOTE in system
    assert PLAIN_TEXT_FORMAT_NOTE not in system


def _qa_state(request: str, draft: str, **extra: Any) -> dict:
    """构造纯问答场景的 respond 状态。"""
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
    """纯问答草稿不满足硬约束（段数/字数）时扩写一次，扩写结果不带用量。"""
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
    """草稿已满足硬约束时不额外调用模型，直接透传。"""
    request = "请用3段话解释 FastAPI，每段至少20个字。"
    draft = "\n\n".join(["甲" * 30, "乙" * 30, "丙" * 30])
    llm = _ScriptedLLM([])

    out = _sync(make_respond_node(llm))(
        _qa_state(request, draft), None
    )

    assert llm.calls == []
    assert out["messages"][0].content == draft


def test_respond_expands_at_most_once() -> None:
    """扩写最多一次：即便扩写后仍不达标也不循环重试。"""
    request = "请用3段话解释 FastAPI，每段至少20个字。"
    llm = _ScriptedLLM(["仍然很短"])

    out = _sync(make_respond_node(llm))(
        _qa_state(request, "短"), None
    )

    assert len(llm.calls) == 1
    assert out["messages"][0].content == "仍然很短"


def test_respond_expands_tool_backed_answer_and_merges_usage() -> None:
    """工具型答案扩写后，两次调用的用量合并成一条 usage_metadata。"""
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
    """任务型收尾不套用问答硬约束，避免把改代码的汇报当作问答扩写。"""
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
    """问答模式路由到专用强模型（answer_llm），主模型不被调用。"""
    main = _FakeLLM("主模型")
    strong = _FakeLLM("强模型")

    out = _sync(make_respond_node(main, answer_llm=strong))(
        _qa_state("解释一下 FastAPI", "草稿"), None
    )

    assert main.seen == []
    assert strong.seen
    assert out["messages"][0].content == "强模型"


def test_respond_keeps_the_main_model_for_task_mode() -> None:
    """任务模式仍用主模型，强模型（answer_llm）不介入。"""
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
    """纯解释类请求注入「一句话结论 → 分点说明机制」的结构提示。"""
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
    """实现步不加解释结构提示，避免干扰编码任务。"""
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
    """没有验证记录时不注入验证失败提示，提示词保持干净。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(), None)
    assert VERIFICATION_FAILED_NOTE.split("{")[0].strip() not in llm.seen[0].content


def test_respond_reports_verification_failure() -> None:
    """验证失败时把命令与问题位置注入系统提示，并要求不要声称已完成。"""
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
    """验证失败但无结构化 issue 时，仍提示「无结构化信息」，不漏报失败。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(verification={"status": "failed"}), None)
    assert "无结构化信息" in llm.seen[0].content


def test_respond_does_not_flag_successful_verification() -> None:
    """验证通过时不注入「不要声称已完成」的警告。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm))(_respond_state(verification={"status": "ok"}), None)
    assert "不要声称已完成" not in llm.seen[0].content


def test_respond_escalates_when_repairs_are_exhausted() -> None:
    """修复轮数达到上限时升级提示「停止再试」。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm, max_repair_rounds=2))(
        _respond_state(verification={"status": "failed"}, retry=2), None
    )
    system = llm.seen[0].content
    assert REPAIRS_EXHAUSTED.split("{")[0].strip() in system
    assert "停止再试" in system


def test_respond_does_not_escalate_below_the_limit() -> None:
    """修复轮数未达上限时不升级，允许继续尝试。"""
    llm = _FakeLLM()
    _sync(make_respond_node(llm, max_repair_rounds=3))(
        _respond_state(verification={"status": "failed"}, retry=1), None
    )
    assert "停止再试" not in llm.seen[0].content


def test_respond_caps_the_issue_list() -> None:
    """验证问题列表截断到前 10 条，避免提示词被大量 issue 撑爆。"""
    llm = _FakeLLM()
    issues = [{"location": f"f{i}.py:1", "message": f"boom{i}"} for i in range(30)]
    _sync(make_respond_node(llm))(
        _respond_state(verification={"status": "failed", "issues": issues}), None
    )
    system = llm.seen[0].content
    assert "f9.py:1" in system
    assert "f10.py:1" not in system


def test_respond_flags_budget_exhaustion_without_changes() -> None:
    """预算耗尽且没有任何改动时，注入预算耗尽提示，说明可能没做成。"""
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
    """最近一次验证通过时不在答复末尾追加失败警告。"""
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
    """确有文件写入时不触发「无改动」警告。"""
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
    """存在验证记录（即便本轮 dirty）时，不提示「未执行自动验证」。"""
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
    """验证被关闭时明确提示「自动验证已关闭」，区别于「没跑起来」。"""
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
        """初始化消息记录。"""
        self.seen: list[Any] = []

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        """首次抛 context-length 400，之后返回成功。"""
        self.seen.append(messages)
        if len(self.seen) == 1:
            raise RuntimeError("Error code: 400 - context_length_exceeded")
        return AIMessage(content="ok")


def _big_history() -> list[Any]:
    """构造含大工具输出的三段历史消息。"""
    return [
        HumanMessage(content="干活"),
        AIMessage(
            content="",
            tool_calls=[{"name": "file_read", "args": {"path": "a.py"}, "id": "c1"}],
        ),
        ToolMessage(content="x" * 5_000, tool_call_id="c1", name="file_read"),
    ]


def _seen_chars(messages: list[Any]) -> int:
    """统计消息内容总字符数，比较请求大小。"""
    return sum(len(str(getattr(m, "content", ""))) for m in messages)


def test_act_retries_with_tighter_budget_on_context_400() -> None:
    """遇到 context-length 400 时收紧预算重试，第二次请求确实更小。"""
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
    """respond 同样在 400 降档后用更小的上下文重试。"""
    llm = _ContextBoomLLM()
    budget = ContextBudget(max_chars=6_000, keep_recent=12, tool_chars=100)
    out = _sync(make_respond_node(llm, budget=budget))(
        {"messages": _big_history(), "plan": ["干活"]}, None
    )

    assert out["messages"][0].content == "ok"
    assert len(llm.seen) == 2
    assert _seen_chars(llm.seen[1]) < _seen_chars(llm.seen[0])
    assert out["context_trim"]["after_chars"] <= 600


def test_system_prompt_requires_retrieval_only_when_needed() -> None:
    """基础提示明确“按需检索”，简单概念题不应为显得严谨而检索。"""
    from ubismart.llm.prompts import SYSTEM_PROMPT

    assert "按需检索" in SYSTEM_PROMPT
    assert "纯概念解释" in SYSTEM_PROMPT
