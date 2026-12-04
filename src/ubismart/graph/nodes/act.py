"""act 节点：调用模型，产出「工具意图」或「当前步骤的小结」。

关键不变量
----------
**act 只在还有轮次预算时才产出 tool_calls。**

这条不变量让路由可以无条件地把带 tool_calls 的消息送去 tools 执行，
从而绝不会留下「有 tool_calls 却没人应答」的消息 —— 那会让下一轮
OpenAI 兼容接口直接报错。超预算时 act 自己产出一条无 tool_calls 的收尾消息。

配置透传
--------
config 原样传给模型，LangGraph 因此能挂上 token 回调，
CLI 侧用 stream_mode="messages" 实现逐字流式输出。

**这里是 async 节点，走 `llm.ainvoke`。**
同步的 `invoke` 会被 LangGraph 丢进线程池执行：既占满一个线程，又让 Ctrl-C
在模型生成期间完全失效（取消信号传不进线程池里的阻塞 HTTP 调用）。
改用 `ainvoke` 之后取消与超时都能顺着事件循环传下去。

读写状态
--------
- 读：`messages`、`plan`/`plan_kinds`/`step_idx`、`tool_rounds`、`retry`、
  `verification`/`review`、`stale_paths`、`memories`/`project_instructions`、
  `recovery_notice`、`worker_context` 等。
- 写：向 `messages` 追加一条 AIMessage，递增 `tool_rounds`，写 `context_trim`
  与 `transient_retries`，预算耗尽时置 `budget_exhausted=True`。

被路由到：planner 之后、repair/nudge 之后，以及 tools 执行完一轮工具后回到
本节点继续推理。它不直接执行工具，只产出工具意图，由 `tools` 统一执行。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.runnables import RunnableConfig

from ubismart.graph.intent import (
    is_explanation_request,
    is_qa_step,
    request_text,
)
from ubismart.graph.plan import EXPLORE, IMPLEMENT, current_step_kind
from ubismart.graph.state import AgentState
from ubismart.identity.instructions import select_instruction_text
from ubismart.llm.context import (
    ContextBudget,
    is_context_length_error,
    observe_usage,
    summarize_messages,
    tighter_budget,
    trim_messages,
)
from ubismart.llm.prompts import (
    ANSWER_STRUCTURE_NOTE,
    DELEGATION_NOTE,
    DELEGATION_NOTE_DISABLED,
    DELEGATION_NOTE_NOT_EXPLORE,
    compose_system_prompt,
    format_review_feedback,
    format_verification_feedback,
)
from ubismart.session.recovery import retry_async

BUDGET_EXHAUSTED_TEMPLATE = "（本步骤已达到工具调用上限 {limit} 轮，停止继续尝试。）"


@dataclass
class _ActDeps:
    """构造时冻结的依赖，避免每个节点调用都重新读配置。

    `forced_llm` 是带强制 `tool_choice` 的模型副本，仅在 nudge 后的 implement
    首轮使用；`trim_budget` 只影响发给模型的上下文，不改动写回 state 的历史。
    """

    llm: BaseChatModel
    max_tool_rounds: int
    allow_write: bool
    max_repair_rounds: int
    trim_budget: ContextBudget
    delegate_enabled: bool
    forced_llm: BaseChatModel | None
    qa_llm: BaseChatModel | None
    rich_text: bool
    retry_attempts: int
    retry_base_delay: float
    retry_max_delay: float
    retry_max_total_wait: float


def _select_model(
    state: AgentState, deps: _ActDeps, force_tool: bool
) -> BaseChatModel:
    """按步骤类型选模型：强制工具 > 单步问答专用 > 常规主模型。

    单步问答（`is_qa_step`）通常只需 chat，不需要长推理；独立 `qa_llm`
    可以把这类请求挡在 thinking 模型之外。
    """
    if force_tool and deps.forced_llm is not None:
        return deps.forced_llm
    if deps.qa_llm is not None and is_qa_step(state):
        return deps.qa_llm
    return deps.llm


def _feedback(state: AgentState, max_repair_rounds: int) -> str:
    """把上一步质量关的结构化结论转成系统提示片段。

    审查优先于验证：审查只会在验证通过后运行，因此它的结论更新。两者不会
    同时成立，这里只是把优先级写明。返回空串表示没有需要注入的反馈。
    """
    # 上一步被质量关拦下时，把结构化问题合成进系统提示 ——
    # 不写回消息历史，否则每轮重试都在往上下文里塞一条伪造口吻的消息。
    #
    # **审查优先**：它总是发生在验证之后，所以它的结论更新。两者也不会同时
    # 成立（审查只在验证通过后才跑），只是优先级把这件事写明确。
    verification = state.get("verification") or {}
    review = state.get("review") or {}
    attempt = state.get("retry", 0)
    if review.get("status") == "blocked":
        return format_review_feedback(
            review, attempt=attempt, limit=max_repair_rounds or attempt
        )
    if verification.get("status") == "failed" and attempt > 0:
        return format_verification_feedback(
            verification,
            attempt=attempt,
            limit=max_repair_rounds or attempt,
            same_failure_count=int(state.get("same_failure_count", 0)),
        )
    return ""


def _delegation_note(state: AgentState, delegate_enabled: bool) -> str:
    """生成委派提示：只有工具已绑定、处于探索步且有预算时才鼓励委派。

    返回空串表示完全不给提示，避免教模型调用一个不存在的工具。
    """
    if not delegate_enabled:
        return ""
    if not state.get("delegation_allowed", True):
        return DELEGATION_NOTE_DISABLED
    if current_step_kind(state) != EXPLORE:
        return DELEGATION_NOTE_NOT_EXPLORE
    budget = max(1, int(state.get("delegation_budget", 1)))
    return DELEGATION_NOTE.format(max_calls=budget)


def _working_set(state: AgentState) -> str:
    """每步刷新的工作集：已改文件、未决问题、本步完成标准。

    这些信息容易在执行中被遗忘，显式重述能降低模型基于过期读取继续操作的概率。
    """
    lines: list[str] = []
    changed = [str(path) for path in (state.get("stale_paths") or []) if str(path)]
    if changed:
        lines.append(
            "- 已改文件（历史读取可能过期，改前重新读）："
            + "、".join(changed[-10:])
        )
    issues: list[str] = []
    verification = state.get("verification") or state.get("last_verification") or {}
    for issue in verification.get("issues") or []:
        if not isinstance(issue, dict):
            continue
        text = (
            f"{issue.get('location', '')} {issue.get('message', '')}".strip()
        )
        if text:
            issues.append(text)
    review = state.get("review") or {}
    for item in review.get("findings") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("severity") or "") == "blocking":
            text = str(item.get("message") or item).strip()
            if text:
                issues.append(text)
    if issues:
        lines.append("- 未决问题：" + "；".join(issues[:5]))
    plan = state.get("plan") or []
    step_idx = int(state.get("step_idx", 0) or 0)
    if 0 <= step_idx < len(plan):
        lines.append(f"- 本步完成标准：{plan[step_idx]}")
    return "\n".join(lines)


def _system_prompt(
    state: AgentState,
    deps: _ActDeps,
    feedback: str,
    delegation_note: str,
    *,
    context_summary: str = "",
    include_memories: bool = True,
) -> str:
    """组装本轮系统提示词。

    `feedback` / `delegation_note` 由调用方按当前状态算出；指令按路径与步骤
    类型分块检索，避免把整份 `AGENTS.md` 都塞进上下文。只有历史真的被裁剪时
    才附加 `context_summary`，否则会与完整历史重复并破坏稳定前缀。
    """
    plan = state.get("plan") or []
    step_idx = int(state.get("step_idx", 0) or 0)
    current_step = (
        str(plan[step_idx]) if 0 <= step_idx < len(plan) else ""
    )
    full_instructions = str(state.get("project_instructions") or "")
    project_instructions = select_instruction_text(
        full_instructions,
        paths=state.get("stale_paths") or [],
        step_kind=current_step_kind(state),
        query=f"{request_text(state)} {current_step}",
        max_chars=6_000,
    )
    system = compose_system_prompt(
        plan=state.get("plan"),
        plan_kinds=state.get("plan_kinds"),
        step_idx=state.get("step_idx", 0),
        step_kind=current_step_kind(state),
        allow_write=deps.allow_write,
        memories=state.get("memories") if include_memories else None,
        project_instructions=project_instructions,
        scenario_prompt=str(state.get("scenario_prompt") or ""),
        skills_index=str(state.get("skills_index") or ""),
        stale_paths=None,
        working_set=_working_set(state),
        feedback=feedback,
        # 上一步没产生任何改动、被 nudge 打回来重做 —— 把它明说给模型听，
        # 否则它只会把同样的事再做一遍
        empty_step=bool(state.get("empty_step_nudged"))
        and not state.get("dirty"),
        # 只有 delegate 工具真的绑定时才提；否则会教模型调用一个不存在的工具
        delegation_note=delegation_note,
        worker_context=str(state.get("worker_context") or ""),
        recovery_notice=str(state.get("recovery_notice") or ""),
        # 只有历史真的被裁剪时才需要摘要；否则它与完整历史重复，
        # 既多花 token，也让本可稳定的前缀每轮变化。
        context_summary=context_summary,
        rich_text=deps.rich_text,
    )
    # 纯问答的最终答案就是 act 的输出（见 respond 的透传），所以结构要求
    # 必须在这里也给到；否则只有走 respond 的只读任务才能享受到。
    if is_qa_step(state) and is_explanation_request(request_text(state)):
        system += "\n\n" + ANSWER_STRUCTURE_NOTE
    return system


def _should_force_tool(state: AgentState, deps: _ActDeps) -> bool:
    """是否在本轮强制 `tool_choice="required"`。

    只在「implement 步 + 被 nudge 过 + 尚无改动 + 本步第一轮」成立，
    用一次强制动作打破模型的空转；后续轮次恢复自动选择。
    """
    # 实测 deepseek-chat 在 implement 步偶尔会连续返回「无 tool_calls」的
    # 空动作（读完文件但不动手）。被 nudge 之后的第一次调用强制 required，
    # 至少让它先读目标文件；后续调用恢复自动选择，留出编辑机会。
    return bool(
        deps.forced_llm is not None
        and current_step_kind(state) == IMPLEMENT
        and bool(state.get("empty_step_nudged"))
        and not state.get("dirty")
        and int(state.get("tool_rounds", 0)) == 0
    )


async def _invoke_model(
    model: BaseChatModel,
    messages: list[Any],
    config: RunnableConfig,
    deps: _ActDeps,
    retry_events: list[dict[str, Any]],
) -> Any:
    """对瞬时错误做有界重试地调用模型，并把用量与重试事件记回调用方。

    只重试可恢复错误（见 `retry_async`）；致命错误原样抛出，由上层决定是否
    降级或恢复。`retry_events` 会被追加，最终计入 `transient_retries`。
    """
    response = await retry_async(
        lambda: model.ainvoke(messages, config),
        attempts=deps.retry_attempts,
        base_delay=deps.retry_base_delay,
        max_delay=deps.retry_max_delay,
        max_total_wait=deps.retry_max_total_wait,
        on_retry=retry_events.append,
        label="act",
    )
    observe_usage(messages, getattr(response, "usage_metadata", None))
    return response


async def _retry_tighter(
    state: AgentState,
    config: RunnableConfig,
    deps: _ActDeps,
    feedback: str,
    delegation_note: str,
    retry_events: list[dict[str, Any]],
) -> tuple[Any, Any]:
    """上下文超长时的降级重试：用更紧的预算重新裁剪后再调用一次。

    返回模型响应与本次裁剪报告；历史写回 state 的内容不受影响，只改变
    这一次发给模型的消息。
    """
    tighter = tighter_budget(deps.trim_budget)
    tighter_history, tighter_report = trim_messages(
        state["messages"], tighter
    )
    context_summary = (
        summarize_messages(tighter_history)
        if tighter_report.changed
        else ""
    )
    include_memories = (
        int(state.get("step_idx", 0) or 0) == 0
        and int(state.get("tool_rounds", 0) or 0) == 0
    )
    tighter_messages = [
        SystemMessage(
            content=_system_prompt(
                state,
                deps,
                feedback,
                delegation_note,
                context_summary=context_summary,
                include_memories=include_memories,
            )
        ),
        *tighter_history,
    ]
    response = await _invoke_model(
        deps.llm, tighter_messages, config, deps, retry_events
    )
    return response, tighter_report


async def _recover_invoke(
    exc: Exception,
    state: AgentState,
    config: RunnableConfig,
    deps: _ActDeps,
    feedback: str,
    delegation_note: str,
    messages: list[Any],
    retry_events: list[dict[str, Any]],
    force_tool: bool,
    trim_report: Any,
) -> tuple[Any, Any]:
    """模型调用异常后的恢复：强制 tool_choice 被拒时回退，超长时收紧预算。

    其它异常继续上抛，避免把致命错误吞成一次“成功但空”的调用。
    """
    if force_tool:
        # 强制 tool_choice 在个别 provider/模式下可能被拒；退回普通调用，
        # 不要让一次强制失败把整个运行打断。
        try:
            response = await _invoke_model(
                deps.llm, messages, config, deps, retry_events
            )
            return response, trim_report
        except Exception as fallback_exc:  # noqa: BLE001
            if not is_context_length_error(fallback_exc):
                raise
            return await _retry_tighter(
                state, config, deps, feedback, delegation_note, retry_events
            )
    if is_context_length_error(exc):
        return await _retry_tighter(
            state, config, deps, feedback, delegation_note, retry_events
        )
    raise


async def _act_impl(
    state: AgentState, config: RunnableConfig, deps: _ActDeps
) -> dict[str, Any]:
    """act 的主体：预算检查 → 组装提示 → 调模型 → 返回状态增量。

    轮次达到上限时不再调用模型，而是产出一条无 tool_calls 的收尾消息并置
    `budget_exhausted`；这是路由可以无条件信任“有 tool_calls 就去执行”的前提。
    """
    rounds = state.get("tool_rounds", 0)
    if rounds >= deps.max_tool_rounds:
        return {
            "messages": [
                AIMessage(
                    content=BUDGET_EXHAUSTED_TEMPLATE.format(
                        limit=deps.max_tool_rounds
                    )
                )
            ],
            "budget_exhausted": True,
        }

    retry_events: list[dict[str, Any]] = []
    feedback = _feedback(state, deps.max_repair_rounds)
    delegation_note = _delegation_note(state, deps.delegate_enabled)
    history, trim_report = trim_messages(state["messages"], deps.trim_budget)
    context_summary = (
        summarize_messages(history) if trim_report.changed else ""
    )
    # 长期记忆只在「第一步、第一轮」注入：它不该在后续轮次反复占用上下文。
    include_memories = (
        int(state.get("step_idx", 0) or 0) == 0
        and int(state.get("tool_rounds", 0) or 0) == 0
    )
    system = _system_prompt(
        state,
        deps,
        feedback,
        delegation_note,
        context_summary=context_summary,
        include_memories=include_memories,
    )
    messages = [SystemMessage(content=system), *history]

    force_tool = _should_force_tool(state, deps)
    model = _select_model(state, deps, force_tool)
    try:
        response = await _invoke_model(
            model, messages, config, deps, retry_events
        )
    except Exception as exc:  # noqa: BLE001
        response, trim_report = await _recover_invoke(
            exc,
            state,
            config,
            deps,
            feedback,
            delegation_note,
            messages,
            retry_events,
            force_tool,
            trim_report,
        )
    return {
        "messages": [response],
        "tool_rounds": rounds + 1,
        "transient_retries": len(retry_events),
        "context_trim": {
            **asdict(trim_report),
            "node": "act",
            "budget_chars": deps.trim_budget.max_chars,
            "budget_tokens": deps.trim_budget.max_tokens,
        },
    }


def make_act_node(
    llm: BaseChatModel,
    *,
    max_tool_rounds: int,
    allow_write: bool = False,
    max_repair_rounds: int = 0,
    budget: ContextBudget | None = None,
    delegate_enabled: bool = False,
    forced_llm: BaseChatModel | None = None,
    qa_llm: BaseChatModel | None = None,
    rich_text: bool = False,
    retry_attempts: int = 3,
    retry_base_delay: float = 1.0,
    retry_max_delay: float = 30.0,
    retry_max_total_wait: float = 60.0,
) -> Callable[[AgentState, RunnableConfig], Awaitable[dict[str, Any]]]:
    """构造 act 节点。

    参数：`llm` 为普通模型；`max_tool_rounds` 是本步工具轮次上限；
    `forced_llm` 为可选的强制 tool_choice 副本；`budget` 是上下文裁剪预算；
    `retry_*` 控制模型调用的瞬时错误重试。返回一个 async 节点函数。
    """
    # 裁剪只影响发给模型的内容，不改动写回 state 的历史
    deps = _ActDeps(
        llm=llm,
        max_tool_rounds=max_tool_rounds,
        allow_write=allow_write,
        max_repair_rounds=max_repair_rounds,
        trim_budget=budget or ContextBudget(),
        delegate_enabled=delegate_enabled,
        forced_llm=forced_llm,
        qa_llm=qa_llm,
        rich_text=rich_text,
        retry_attempts=retry_attempts,
        retry_base_delay=retry_base_delay,
        retry_max_delay=retry_max_delay,
        retry_max_total_wait=retry_max_total_wait,
    )

    async def act(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        """图节点入口：把调用委托给 `_act_impl`。"""
        return await _act_impl(state, config, deps)

    return act
