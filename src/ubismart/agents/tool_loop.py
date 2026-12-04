"""角色化 worker 的共享工具循环。

explore / review / implement 三个 worker 的骨架相同：模型产出 tool_calls，
宿主并发执行只读调用（写调用由各角色自己串行化），结果回灌，循环到模型
不再要工具、预算耗尽或超时。这里只抽循环本身；工具集、提示词、报告
schema 与工具执行细节由调用方注入，避免三套实现继续漂移。

安全边界不变：循环不决定工具暴露与否，也不绕过审批；执行器由调用方
提供，explore/review 的执行器只绑定只读白名单，implement 的执行器仍走
worktree + write_scope。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig

from ubismart.llm.context import (
    ContextBudget,
    observe_usage,
    trim_messages,
)
from ubismart.protocol.messages import text_of
from ubismart.session.recovery import retry_async


@dataclass(slots=True)
class ToolOutcome:
    """一次工具执行的归一结果：回灌给模型的文本、成败标记与耗时。

    `ok=False` 不中止循环，只作为证据可靠性与最终状态（partial）的依据。
    """

    content: str
    ok: bool = True
    duration_ms: int = 0


# (name, call_id, args, round_index, index) -> outcome
ToolExecutor = Callable[
    [str, str, dict[str, Any], int, int], Awaitable[ToolOutcome]
]


@dataclass(slots=True)
class ProgressPolicy:
    """进展检测：连续若干轮没有新增证据就收尾。"""

    evidence_key: Callable[[dict[str, Any]], str | None]
    max_stale_rounds: int = 2


@dataclass(slots=True)
class ToolLoopResult:
    """一次工具循环的完整结果与统计，供调用方组装报告、审计与评测。

    各布尔标记互相独立：`timed_out` / `budget_exhausted` / `stale_exhausted`
    都可能同时置 `truncated=True`，表示结果可能不完整而非失败。
    """

    final_text: str = ""
    rounds: int = 0
    records: list[dict[str, Any]] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    llm_ms: int = 0
    tool_ms: int = 0
    cancelled: bool = False
    timed_out: bool = False
    budget_exhausted: bool = False
    truncated: bool = False
    stale_exhausted: bool = False
    responded: bool = False
    error: str = ""
    # 上下文裁剪统计：便于评测与审计判断 worker 是否顶到预算。
    trimmed_rounds: int = 0
    trimmed_chars: int = 0


def _usage(message: Any) -> tuple[int, int]:
    """从模型消息里取 `(input_tokens, output_tokens)`；provider 未回报时按 0 计。"""
    meta = getattr(message, "usage_metadata", None) or {}
    return (
        int(meta.get("input_tokens") or 0),
        int(meta.get("output_tokens") or 0),
    )


async def run_tool_loop(
    *,
    llm: BaseChatModel,
    messages: list[Any],
    config: RunnableConfig | None,
    max_rounds: int,
    timeout_s: float,
    max_tokens: int,
    cancel: Callable[[], bool] | None,
    executor: ToolExecutor,
    max_concurrent_tools: int,
    retry_attempts: int,
    retry_base_delay: float,
    retry_max_delay: float,
    retry_max_total_wait: float,
    label: str,
    timeout_error: str = "工具循环超时",
    progress: ProgressPolicy | None = None,
    context_budget: ContextBudget | None = None,
) -> ToolLoopResult:
    """驱动一次「模型 ⇄ 工具」循环。

    `messages` 会被就地追加响应与 ToolMessage；调用方保留同一列表即可拿到
    完整轨迹。工具调用按原始顺序回填，执行本身受并发信号量限制。
    """
    result = ToolLoopResult()

    async def _invoke_once() -> Any:
        """带重试与退避地调用一次模型。"""
        return await retry_async(
            lambda: llm.ainvoke(messages, config),
            attempts=retry_attempts,
            base_delay=retry_base_delay,
            max_delay=retry_max_delay,
            max_total_wait=retry_max_total_wait,
            label=label,
        )

    async def _run_one(
        index: int,
        call: dict[str, Any],
        round_index: int,
        semaphore: asyncio.Semaphore,
    ) -> tuple[str, str, dict[str, Any], ToolOutcome]:
        """在并发信号量下执行单个工具调用，异常回灌为失败结果。"""
        name = str(call.get("name", ""))
        call_id = str(call.get("id", "")) or f"r{round_index}-{index}"
        args = dict(call.get("args") or {})
        if cancel is not None and cancel():
            # 取消后不再产生新的副作用；占位结果让 tool_call 仍有应答。
            return name, call_id, args, ToolOutcome(
                content="已取消，未执行。", ok=False
            )
        async with semaphore:
            try:
                outcome = await executor(
                    name, call_id, args, round_index, index
                )
            except Exception as exc:  # noqa: BLE001 - 工具失败回灌给模型
                outcome = ToolOutcome(
                    content=(
                        f"工具执行异常：{type(exc).__name__}: {exc}"
                    ),
                    ok=False,
                )
        return name, call_id, args, outcome

    async def _loop() -> None:
        """推进模型–工具循环直到无工具调用或触发终止条件。"""
        evidence_seen: set[str] = set()
        stale_rounds = 0
        for round_index in range(1, max(1, int(max_rounds)) + 1):
            if cancel is not None and cancel():
                result.cancelled = True
                return
            result.rounds = round_index
            if context_budget is not None and context_budget.enabled:
                # 每次模型调用前裁一次；只截内容、不丢消息，保持
                # tool_call ↔ ToolMessage 配对。调用方持有同一个列表，
                # 就地替换即可。
                history, report = trim_messages(messages, context_budget)
                if report.changed:
                    messages[:] = history
                    result.trimmed_rounds += 1
                    result.trimmed_chars += (
                        report.before_chars - report.after_chars
                    )
            llm_started = time.monotonic()
            response = await _invoke_once()
            observe_usage(
                messages, getattr(response, "usage_metadata", None)
            )
            result.llm_ms += int((time.monotonic() - llm_started) * 1000)
            result.responded = True
            used_in, used_out = _usage(response)
            result.input_tokens += used_in
            result.output_tokens += used_out
            messages.append(response)
            if (
                max_tokens > 0
                and result.input_tokens + result.output_tokens >= max_tokens
            ):
                result.budget_exhausted = True
                result.truncated = True
                result.final_text = text_of(response).strip()
                return

            calls = getattr(response, "tool_calls", None) or []
            if not calls:
                result.final_text = text_of(response).strip()
                return
            if cancel is not None and cancel():
                result.cancelled = True
                return

            semaphore = asyncio.Semaphore(
                max(1, int(max_concurrent_tools or 1))
            )
            outcomes = await asyncio.gather(
                *(
                    _run_one(index, call, round_index, semaphore)
                    for index, call in enumerate(calls)
                )
            )
            round_new_evidence = False
            for name, call_id, args, outcome in outcomes:
                result.tool_ms += outcome.duration_ms
                result.records.append(
                    {
                        "call_id": call_id,
                        "name": name,
                        "args": args,
                        "ok": outcome.ok,
                        "duration_ms": outcome.duration_ms,
                        "round": round_index,
                    }
                )
                messages.append(
                    ToolMessage(
                        content=outcome.content,
                        tool_call_id=call_id,
                        name=name,
                    )
                )
                if progress is not None and outcome.ok:
                    key = progress.evidence_key(
                        {"name": name, "args": args}
                    )
                    if key and key not in evidence_seen:
                        evidence_seen.add(key)
                        round_new_evidence = True
                if progress is not None:
                    if round_new_evidence:
                        stale_rounds = 0
                    else:
                        stale_rounds += 1
                    if stale_rounds >= max(1, int(progress.max_stale_rounds)):
                        result.stale_exhausted = True
                        result.truncated = True
                        return
            if cancel is not None and cancel():
                result.cancelled = True
                return
        # 跑满轮次时仍有工具调用：报告可能不完整
        result.truncated = True

    try:
        if timeout_s and float(timeout_s) > 0:
            await asyncio.wait_for(_loop(), timeout=float(timeout_s))
        else:
            await _loop()
    except TimeoutError:
        result.timed_out = True
        result.error = timeout_error
    except Exception as exc:  # noqa: BLE001 - worker 失败不能拖垮主图
        result.error = f"{type(exc).__name__}: {exc}"
    return result
