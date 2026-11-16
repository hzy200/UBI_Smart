"""respond 节点：汇总执行过程，产出面向用户的最终答复。

用不带工具的模型实例，避免它在收尾阶段又发起新的动作。

与 act 一样是 **async 节点**：收尾这次调用往往最长，若走同步 `invoke`，
Ctrl-C 在它生成期间不生效（见 graph/nodes/act.py 的说明）。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from ubismart.graph.grounding import answer_evidence, grounding_note
from ubismart.graph.intent import (
    AnswerConstraints,
    constraints_met,
    parse_answer_constraints,
    request_text,
)
from ubismart.graph.plan import IMPLEMENT
from ubismart.graph.state import AgentState
from ubismart.llm.context import (
    ContextBudget,
    is_context_length_error,
    observe_usage,
    summarize_messages,
    tighter_budget,
    trim_messages,
)
from ubismart.llm.prompts import (
    PLAIN_TEXT_FORMAT_NOTE,
    RESPOND_ANSWER_INSTRUCTION,
    RESPOND_ANSWER_PROMPT,
    RESPOND_EXPAND_INSTRUCTION,
    RESPOND_EXPAND_PROMPT,
    RESPOND_TASK_INSTRUCTION,
    RESPOND_TASK_PROMPT,
    RICH_TEXT_FORMAT_NOTE,
)
from ubismart.protocol.messages import text_of
from ubismart.session.recovery import retry_async

VERIFICATION_FAILED_NOTE = (
    "注意：本次运行的验证（{command}）**失败了**。\n"
    "结果：{summary}\n"
    "发现以下问题：\n{issues}\n"
    "{attempts}"
    "请在答复中如实说明任务未通过验证，不要声称已完成。"
)

VERIFICATION_ERROR_NOTE = (
    "注意：本次运行的自动验证**没有跑起来**（执行环境异常，不是测试失败）。\n"
    "结果：{summary}\n"
    "请在答复中如实说明「未能验证」，不要声称测试通过或任务已完成；"
    "必要时提示用户检查沙箱环境后重试。"
)

REPAIRS_EXHAUSTED = (
    "已经连续尝试修复 {attempt} 次仍未通过，请停止再试，"
    "明确指出你认为问题出在哪里、以及需要什么信息或授权才能继续。\n"
)

BUDGET_EXHAUSTED_NOTE = (
    "注意：有一步在达到工具调用上限时停下，且没有产生任何文件改动，"
    "该步骤很可能并没有完成。请在答复中如实说明未完成的部分，不要声称任务已完成。"
)

NO_CHANGES_NOTE = (
    "注意：本次运行**没有通过文件工具产生任何文件改动**。"
    "如果任务要求实现或修改代码，不要声称已经完成；"
    "请如实说明未完成的部分和你尝试过的方向。"
)

NO_CHANGES_SUFFIX = (
    "\n\n（系统提示：本次运行没有通过文件工具产生任何文件改动。"
    "若任务要求实现或修改代码，以上答复不能视为已完成；请先核对 git diff。）"
)

VERIFICATION_MISSING_NOTE = (
    "注意：本次运行**产生了文件改动**，但没有执行过自动验证。"
    "请在答复中如实说明「未能验证」，不要声称测试通过或任务已完成；"
    "必要时提示用户自行运行测试。"
)

VERIFICATION_DISABLED_NOTE = (
    "注意：本次运行**产生了文件改动**，但自动验证已被关闭。"
    "请在答复中如实说明「未验证」，不要声称测试通过。"
)

VERIFICATION_MISSING_SUFFIX = (
    "\n\n（系统提示：本次运行产生了文件改动，但没有执行自动验证。"
    "以上答复不能视为已验证。）"
)

VERIFICATION_DISABLED_SUFFIX = (
    "\n\n（系统提示：本次运行产生了文件改动，但自动验证已关闭，"
    "改动未经验证。）"
)

CANCELLED_NOTE = (
    "注意：用户已**取消**本次运行。请简要说明已经完成的部分、"
    "哪些工作没有执行，以及恢复运行需要什么信息；不要声称任务已全部完成。"
)

ABORTED_NOTE = (
    "注意：本次运行被用户**中止**，但已完成部分会保留。请说明："
    "1) 已完成并验证的产物；2) 卡在哪一步；3) 建议的下一步。"
    "不要声称任务已全部完成。"
)

CONTRACT_CLARIFY_NOTE = (
    "注意：本次运行**没有执行任何任务**，因为验收契约存在未知项。"
    "请在答复中先向用户逐条提出澄清问题，不要声称已开始执行或已完成；"
    "用户补齐信息后再继续。"
)

PLAN_REVIEW_NOTE = (
    "注意：本次运行**没有执行任何任务**，因为计划评审未通过。"
    "请在答复中说明计划存在的问题与建议的修改方向，不要声称已开始执行。"
)


@dataclass
class _RespondDeps:
    llm: BaseChatModel
    answer_llm: BaseChatModel | None
    max_repair_rounds: int
    budget: ContextBudget
    rich_text: bool
    verify_enabled: bool
    retry_attempts: int
    retry_base_delay: float
    retry_max_delay: float
    retry_max_total_wait: float


def _last_verification(state: AgentState) -> dict[str, Any]:
    # replan 会清空 verification（旧结论针对旧做法）；收尾要看运行级快照。
    return (
        state.get("last_verification")
        or state.get("verification")
        or {}
    )


def _current_run_messages(state: AgentState) -> list[Any]:
    """只取本轮消息：checkpoint 里还留着前几轮的工具调用轨迹。"""
    messages = state.get("messages") or []
    for index in range(len(messages) - 1, -1, -1):
        if isinstance(messages[index], HumanMessage):
            return list(messages[index + 1:])
    return list(messages)


def _last_answer_message(messages: list[Any]) -> AIMessage | None:
    for message in reversed(messages):
        if isinstance(message, AIMessage) and not getattr(
            message, "tool_calls", None
        ):
            if text_of(message).strip():
                return message
    return None


def _pure_chat_answer(state: AgentState) -> AIMessage | None:
    """单步、无工具、无改动的问答运行，act 的输出就是最终答案。

    这类运行若再走一次 respond，提示词会要求「不要重复前面步骤已经说过的
    内容」，模型只能交出一段「已按要求回答……」的摘要；而前端又会把最后
    一条 assistant 消息标成「最终回答」，真正的答案反而被降级成过程消息。
    直接透传既保住内容，也省一次模型调用。
    """
    if int(state.get("step_idx", 0) or 0) != 0:
        return None
    if len(state.get("plan") or []) != 1:
        return None
    if state.get("dirty") or state.get("run_dirty"):
        return None
    if state.get("budget_exhausted") or state.get("empty_step_nudged"):
        return None
    if state.get("steering_cancelled") or state.get("steering_aborted"):
        return None
    if state.get("contract_unknowns") or state.get("plan_review_failed"):
        return None
    # 编排 worker 的结论不在主消息里；这种运行仍然需要一次汇总。
    if state.get("worker_context") or state.get("worker_results"):
        return None
    if str(state.get("execution_mode") or "") == "orchestrated":
        return None
    if _last_verification(state):
        return None

    run_messages = _current_run_messages(state)
    if any(isinstance(message, ToolMessage) for message in run_messages):
        return None
    return _last_answer_message(run_messages)


def _verification_note(
    verification: dict[str, Any], state: AgentState, max_repair_rounds: int
) -> str:
    if verification.get("status") == "error":
        return "\n\n" + VERIFICATION_ERROR_NOTE.format(
            summary=str(verification.get("summary", "")).strip()
            or "（无摘要）",
        )
    if verification.get("status") != "failed":
        return ""
    issues = verification.get("issues") or []
    listed = "\n".join(
        f"- {i.get('location', '')} {i.get('message', '')}".strip()
        for i in issues[:10]
    )
    attempt = state.get("retry", 0)
    exhausted = attempt > 0 and attempt >= max_repair_rounds
    return "\n\n" + VERIFICATION_FAILED_NOTE.format(
        command=verification.get("command", ""),
        summary=str(verification.get("summary", "")).strip() or "（无摘要）",
        issues=listed or "（无结构化信息）",
        attempts=(
            REPAIRS_EXHAUSTED.format(attempt=attempt) if exhausted else ""
        ),
    )


def _guard_notes(state: AgentState, *, verify_enabled: bool = True) -> str:
    notes = ""
    if state.get("contract_unknowns"):
        notes += "\n\n" + CONTRACT_CLARIFY_NOTE
    elif state.get("plan_review_failed"):
        notes += "\n\n" + PLAN_REVIEW_NOTE

    # 与 routing 的判定对齐：预算耗尽且没改动，说明这一步没做成
    if state.get("budget_exhausted") and not state.get("dirty"):
        notes += "\n\n" + BUDGET_EXHAUSTED_NOTE

    # 运行级护栏：多步任务没有通过文件工具真正改过源码，收尾时必须提醒模型
    # 别编造完成。这里不能只看 run_dirty：pytest/清缓存也会让它变真，而源码
    # 一行未改（实测出现过“声称改了 6 处、git diff 为空”）。
    # 旧 checkpoint 没有 file_dirty 时回退到旧的 run_dirty 判定，避免误报。
    file_dirty = state.get("file_dirty")
    if file_dirty is None:
        file_dirty = state.get("run_dirty", False)
    if not file_dirty and len(state.get("plan") or []) > 1:
        notes += "\n\n" + NO_CHANGES_NOTE

    # 多步任务的早期实现步会跳过验证；若 replan 砍掉剩余步骤、或最后一步
    # 没有新改动，整轮可能从未跑过验证，而 verification 为空不会触发
    # “验证失败”提示。这里用运行级 run_dirty 补上确定性护栏。
    if state.get("run_dirty") and not _last_verification(state):
        notes += "\n\n" + (
            VERIFICATION_MISSING_NOTE
            if verify_enabled
            else VERIFICATION_DISABLED_NOTE
        )

    if state.get("steering_aborted"):
        notes += "\n\n" + ABORTED_NOTE
    elif state.get("steering_cancelled"):
        notes += "\n\n" + CANCELLED_NOTE

    summary = summarize_messages(state["messages"])
    if summary:
        notes += (
            "\n\n较早上下文摘要（原始消息可能已裁剪；"
            "需要精确内容时请重新读取文件）：\n" + summary
        )
    return notes


def _is_task_mode(state: AgentState) -> bool:
    """收尾该用工程任务模板还是问答模板。

    有实际改动、有实现步、有失败/取消/契约待澄清 —— 用户要看的是
    「做了什么、证据、怎么验证」；其余运行按问答处理，避免把完整答案
    压成执行摘要。
    """
    if state.get("dirty") or state.get("run_dirty"):
        return True
    if IMPLEMENT in (state.get("plan_kinds") or []):
        return True
    verification = _last_verification(state)
    if str(verification.get("status") or "") in {"failed", "error"}:
        return True
    if str((state.get("review") or {}).get("status") or "") == "blocked":
        return True
    if state.get("budget_exhausted"):
        return True
    if state.get("steering_cancelled") or state.get("steering_aborted"):
        return True
    if state.get("contract_unknowns") or state.get("plan_review_failed"):
        return True
    return False


def _respond_prompt(
    state: AgentState,
    deps: _RespondDeps,
    constraints: Any | None = None,
) -> tuple[str, str]:
    if _is_task_mode(state):
        base, instruction = RESPOND_TASK_PROMPT, RESPOND_TASK_INSTRUCTION
    else:
        base, instruction = RESPOND_ANSWER_PROMPT, RESPOND_ANSWER_INSTRUCTION
    base = base.format(
        format_note=(
            RICH_TEXT_FORMAT_NOTE if deps.rich_text else PLAIN_TEXT_FORMAT_NOTE
        )
    )
    # 把硬约束放进第一次请求，避免先生成一版不合规的答案再扩写。
    if constraints is not None and constraints.active:
        instruction += (
            f"\n\n硬性格式要求：{constraints.describe()}。"
            "必须直接满足；不要用元叙述或重复来凑字数。"
        )

    # 长期记忆只在 planner / 首次 act 注入；收尾阶段依赖对话与证据，
    # 不再重复携带同一批事实。
    system = base
    verification = _last_verification(state)
    system += _verification_note(
        verification, state, deps.max_repair_rounds
    )
    system += _guard_notes(state, verify_enabled=deps.verify_enabled)
    return system, instruction


async def _invoke_model(
    model: BaseChatModel,
    messages: list[Any],
    config: RunnableConfig,
    deps: _RespondDeps,
    retry_events: list[dict[str, Any]],
) -> Any:
    answer = await retry_async(
        lambda: model.ainvoke(messages, config),
        attempts=deps.retry_attempts,
        base_delay=deps.retry_base_delay,
        max_delay=deps.retry_max_delay,
        max_total_wait=deps.retry_max_total_wait,
        on_retry=retry_events.append,
        label="respond",
    )
    observe_usage(messages, getattr(answer, "usage_metadata", None))
    return answer


async def _invoke_tighter(
    state: AgentState,
    config: RunnableConfig,
    deps: _RespondDeps,
    model: BaseChatModel,
    system: str,
    instruction: str,
    retry_events: list[dict[str, Any]],
) -> tuple[Any, Any]:
    tighter = tighter_budget(deps.budget)
    tighter_history, tighter_report = trim_messages(
        state["messages"], tighter
    )
    messages = [
        SystemMessage(content=system),
        *tighter_history,
        HumanMessage(content=instruction),
    ]
    answer = await _invoke_model(
        model, messages, config, deps, retry_events
    )
    return answer, tighter_report


def _append_note(answer: Any, note: str) -> Any:
    return answer.model_copy(
        update={"content": text_of(answer).rstrip() + note}
    )


def _apply_deterministic_notes(
    answer: Any,
    verification: dict[str, Any],
    state: AgentState,
    *,
    verify_enabled: bool = True,
) -> tuple[Any, dict[str, int]]:
    # 确定性护栏：模型可能忽略提示，仍然声称成功。验证失败是事实，
    # 直接追加到用户可见的答复里，不依赖模型自觉。
    if verification.get("status") == "failed":
        summary = str(verification.get("summary", "")).strip()
        note = (
            "\n\n（系统提示：本次运行最后一次自动验证未通过"
            + (f"：{summary}" if summary else "")
            + "。以上答复不能视为任务已完成。）"
        )
        answer = _append_note(answer, note)
    elif verification.get("status") == "error":
        summary = str(verification.get("summary", "")).strip()
        note = (
            "\n\n（系统提示：本次运行的自动验证未能执行"
            + (f"：{summary}" if summary else "")
            + "。这不代表验证通过，以上答复不能视为任务已完成。）"
        )
        answer = _append_note(answer, note)

    # 有改动却整轮没有验证结论：不能只靠模型自觉说“测过了”。
    if state.get("run_dirty") and not verification:
        answer = _append_note(
            answer,
            (
                VERIFICATION_MISSING_SUFFIX
                if verify_enabled
                else VERIFICATION_DISABLED_SUFFIX
            ),
        )

    # 多步任务没有文件工具改动：即使模型声称“已改完”，也要在用户可见答复里
    # 明确标出。只看 file_dirty，不能被 shell 的 run_dirty 掩盖。
    file_dirty = state.get("file_dirty")
    if file_dirty is None:
        file_dirty = state.get("run_dirty", False)
    if not file_dirty and len(state.get("plan") or []) > 1:
        answer = _append_note(answer, NO_CHANGES_SUFFIX)

    # 取消/中止是用户可见的事实，同样不能只靠模型自觉。
    if state.get("steering_aborted"):
        answer = _append_note(
            answer,
            "\n\n（系统提示：本次运行已按用户要求中止；"
            "已完成部分已保留，未完成部分没有执行。）",
        )
    elif state.get("steering_cancelled"):
        answer = _append_note(
            answer, "\n\n（系统提示：本次运行已按用户要求取消。）"
        )
    unknowns = state.get("contract_unknowns") or []
    if unknowns:
        listed = "\n".join(f"- {item}" for item in unknowns[:10])
        answer = _append_note(
            answer,
            "\n\n（系统提示：任务尚未执行。请先确认以下未知项：\n"
            f"{listed}\n）",
        )
    review = state.get("contract_review") or {}
    if state.get("plan_review_failed") and review.get("reasons"):
        listed = "\n".join(
            f"- {item}" for item in (review.get("reasons") or [])[:10]
        )
        answer = _append_note(
            answer,
            "\n\n（系统提示：计划评审未通过，任务尚未执行：\n"
            f"{listed}\n）",
        )
    # 零模型成本的 grounding：答复里引用的路径/任务若在本轮证据里找不到，
    # 就在末尾明确标注“未验证”，不删改原文。
    total_refs, unverified_refs = answer_evidence(text_of(answer), state)
    note = grounding_note(text_of(answer), state)
    grounded = _append_note(answer, note) if note else answer
    return grounded, {"total": total_refs, "unverified": unverified_refs}


def _merge_usage(*messages: Any) -> dict[str, int] | None:
    total = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    found = False
    for message in messages:
        meta = getattr(message, "usage_metadata", None) or {}
        if not meta:
            continue
        found = True
        for key in total:
            total[key] += int(meta.get(key) or 0)
    return total if found else None


def _needs_expansion(answer: Any, constraints: AnswerConstraints) -> bool:
    return constraints.active and not constraints_met(
        text_of(answer), constraints
    )


async def _expand_answer(
    state: AgentState,
    config: RunnableConfig,
    deps: _RespondDeps,
    model: BaseChatModel,
    draft: Any,
    constraints: AnswerConstraints,
    retry_events: list[dict[str, Any]],
) -> Any | None:
    """按硬约束做**一次**有界扩写；失败时保留草稿。"""
    history_source = list(state["messages"])
    if not history_source or history_source[-1] is not draft:
        history_source.append(draft)
    history, _ = trim_messages(history_source, deps.budget)
    messages = [
        SystemMessage(
            content=RESPOND_EXPAND_PROMPT.format(
                requirements=constraints.describe()
            )
        ),
        *history,
        HumanMessage(content=RESPOND_EXPAND_INSTRUCTION),
    ]
    try:
        return await _invoke_model(
            model, messages, config, deps, retry_events
        )
    except Exception:  # noqa: BLE001 - 扩写是增强，失败保留原答案
        return None


async def _respond_impl(
    state: AgentState, config: RunnableConfig, deps: _RespondDeps
) -> dict[str, Any]:
    task_mode = _is_task_mode(state)
    constraints = (
        AnswerConstraints()
        if task_mode
        else parse_answer_constraints(request_text(state))
    )
    # 配置了问答专用模型时，纯问答也走一次收尾生成，让更强的模型有机会
    # 重写 act 的草稿；代价是额外一次调用。
    answer_model = None if task_mode else deps.answer_llm
    model = answer_model or deps.llm

    # 纯问答的答案是 act 当场生成的，再让模型「总结」一次只会得到摘要。
    pure_answer = _pure_chat_answer(state)
    if pure_answer is not None and answer_model is None:
        verification = _last_verification(state)
        retry_events: list[dict[str, Any]] = []
        if constraints_met(text_of(pure_answer), constraints):
            answer, grounding = _apply_deterministic_notes(
                pure_answer,
                verification,
                state,
                verify_enabled=deps.verify_enabled,
            )
            # act 的用量已经计过一次；透传的是同一条消息，不能重复计费。
            answer = answer.model_copy(update={"usage_metadata": None})
            return {
                "messages": [answer],
                "run_status": "finished",
                "transient_retries": 0,
                "grounding_evidence": grounding,
            }

        expanded = await _expand_answer(
            state, config, deps, model, pure_answer, constraints, retry_events
        )
        answer = expanded or pure_answer
        answer, grounding = _apply_deterministic_notes(
            answer,
            verification,
            state,
            verify_enabled=deps.verify_enabled,
        )
        # 草稿的用量已经计过；只上报扩写那一次。
        answer = answer.model_copy(
            update={
                "usage_metadata": (
                    getattr(expanded, "usage_metadata", None)
                    if expanded is not None
                    else None
                )
            }
        )
        return {
            "messages": [answer],
            "run_status": "finished",
            "transient_retries": len(retry_events),
            "grounding_evidence": grounding,
        }

    system, instruction = _respond_prompt(state, deps, constraints)
    retry_events = []
    verification = _last_verification(state)
    history, trim_report = trim_messages(state["messages"], deps.budget)
    messages = [
        SystemMessage(content=system),
        *history,
        HumanMessage(content=instruction),
    ]
    try:
        answer = await _invoke_model(
            model, messages, config, deps, retry_events
        )
    except Exception as exc:  # noqa: BLE001
        if not is_context_length_error(exc):
            raise
        answer, trim_report = await _invoke_tighter(
            state, config, deps, model, system, instruction, retry_events
        )

    if not task_mode and _needs_expansion(answer, constraints):
        expanded = await _expand_answer(
            state, config, deps, model, answer, constraints, retry_events
        )
        if expanded is not None:
            answer = expanded.model_copy(
                update={"usage_metadata": _merge_usage(answer, expanded)}
            )

    answer, grounding = _apply_deterministic_notes(
        answer,
        verification,
        state,
        verify_enabled=deps.verify_enabled,
    )
    return {
        "messages": [answer],
        "run_status": "finished",
        "transient_retries": len(retry_events),
        "grounding_evidence": grounding,
        "context_trim": {
            **{
                "trimmed": trim_report.trimmed,
                "before_chars": trim_report.before_chars,
                "after_chars": trim_report.after_chars,
                "before_tokens": trim_report.before_tokens,
                "after_tokens": trim_report.after_tokens,
                "escalated": trim_report.escalated,
                "budget_chars": deps.budget.max_chars,
                "budget_tokens": deps.budget.max_tokens,
            },
            "node": "respond",
        },
    }


def make_respond_node(
    llm: BaseChatModel,
    *,
    answer_llm: BaseChatModel | None = None,
    max_repair_rounds: int = 0,
    budget: ContextBudget | None = None,
    rich_text: bool = False,
    verify_enabled: bool = True,
    retry_attempts: int = 3,
    retry_base_delay: float = 1.0,
    retry_max_delay: float = 30.0,
    retry_max_total_wait: float = 60.0,
) -> Callable[[AgentState, RunnableConfig], Awaitable[dict[str, Any]]]:
    deps = _RespondDeps(
        llm=llm,
        answer_llm=answer_llm,
        max_repair_rounds=max_repair_rounds,
        budget=budget or ContextBudget(),
        rich_text=rich_text,
        verify_enabled=verify_enabled,
        retry_attempts=retry_attempts,
        retry_base_delay=retry_base_delay,
        retry_max_delay=retry_max_delay,
        retry_max_total_wait=retry_max_total_wait,
    )

    async def respond(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        return await _respond_impl(state, config, deps)

    return respond
