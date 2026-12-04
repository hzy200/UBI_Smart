"""上下文裁剪。

长会话的变化主要来自**工具结果**：一次 `file_read` 可能就是几千字符，多步任务
下来轻松堆到几十万字符。

**唯一的不变量：只截断内容，绝不丢弃消息。**

丢弃消息会破坏 `tool_calls` ↔ `tool_call_id` 的配对，下一轮 OpenAI 兼容接口
直接报错 —— 这是 W2 就踩过并专门立过不变量的坑。截断内容不动结构，
配对永远是完整的。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    ToolMessage,
)

# 硬裁剪档位：先降到 SOFT，仍超预算再降到 HARD
HARD_TOOL_CHARS = 300
# 历史 assistant 的推理在发送副本里降为空格占位符：provider 只需要最近一条
# assistant 的真实推理，旧推理是纯输入成本（与 deepseek 的 wire 处理一致）。
_OLD_REASONING_PLACEHOLDER = " "
_REASONING_TRIM_NOTE = "\n…（推理已裁剪）"

# 角色级 token 上限；字符上限也按同一数值收紧（CJK 约 1 字/token）。
ROLE_TOKEN_CAPS: dict[str, int] = {
    "planner": 12_000,
    "act": 60_000,
    "explore": 30_000,
    "review": 30_000,
    "implement": 60_000,
    "respond": 20_000,
}
# tool schema 不体现在 messages 里，用固定预留近似。
ROLE_SCHEMA_OVERHEAD: dict[str, int] = {
    "act": 1_500,
    "explore": 800,
    "review": 800,
    "implement": 1_200,
    "respond": 0,
    "planner": 0,
}

# 用 provider 的 usage_metadata 校准字符估算；全局 EWMA，测试可 reset。
_CALIBRATION_LOCK = threading.Lock()
_CALIBRATION_RATIO = 1.0
_CALIBRATION_SAMPLES = 0


@dataclass(frozen=True, slots=True)
class ContextBudget:
    """字符/估算 token 双预算；都为 0 或 keep_recent<=0 表示不裁剪。"""

    max_chars: int = 60_000
    keep_recent: int = 12
    tool_chars: int = 1_500
    # 0 = 只按字符预算；>0 时按保守估算的 token 数再兜一层。
    max_tokens: int = 0
    # tool schema 等不在 messages 里的固定开销；只参与 token 预算判断。
    overhead_tokens: int = 0
    # 最近一条 assistant 的推理内容上限；0 = 不裁剪推理。
    # 历史推理在发送副本里本来就会降为占位符（见 `_strip_old_reasoning`），
    # 这里兜住“最后一条推理本身就很长”的情况。
    reasoning_chars: int = 8_000
    # 检索类工具结果的字符上限；0 = 沿用 `tool_chars`。检索一次可能渲染
    # 数千字证据，按普通工具压到 1.5k 会把支持结论的片段截掉。
    retrieval_chars: int = 0

    @property
    def enabled(self) -> bool:
        """是否启用上下文裁剪：有上限且保留最近消息与工具输出。"""
        return (
            (self.max_chars > 0 or self.max_tokens > 0)
            and self.keep_recent > 0
            and self.tool_chars > 0
        )


@dataclass(slots=True)
class TrimReport:
    """一次裁剪的结果度量。

    `trimmed` 是被截断的消息条数（含降档阶段重复截断的计数）；`escalated`
    表示进入了第二阶段的最近窗口降档。`changed` 供调用方判断是否需要更新。
    """

    trimmed: int = 0
    before_chars: int = 0
    after_chars: int = 0
    before_tokens: int = 0
    after_tokens: int = 0
    escalated: bool = False
    # 被降为占位符/截断的推理内容条数；不参与 `changed`（它只表示正文裁剪）。
    reasoning_trimmed: int = 0

    @property
    def changed(self) -> bool:
        """是否有内容被裁剪。"""
        return self.trimmed > 0


def _content_text_len(content: Any) -> int:
    """content 里的**真实文本**长度。

    `str` 直接算；content blocks 列表只累加 `type == "text"` 的文本块
    —— 用 `len(str(list))` 会连结构符号一起算，虚高得离谱。
    """
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for block in content:
            if isinstance(block, str):
                total += len(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                total += len(str(block.get("text", "")))
        return total
    return len(str(content))


# 每消息指标缓存：`trim_messages` 在多档降级里会反复求总量，同一批消息
# 可能被扫 5+ 次。按对象身份缓存并持有引用（防止 id 复用造成串味），
# 达到上限整体清空，长会话不会无限增长。
_MESSAGE_METRICS: dict[int, tuple[AnyMessage, int, int]] = {}
_MESSAGE_METRICS_MAX = 2048


def _message_metrics(message: AnyMessage) -> tuple[int, int]:
    """返回 (字符数, token 估算)；同一消息对象只计算一次。"""
    key = id(message)
    cached = _MESSAGE_METRICS.get(key)
    if cached is not None and cached[0] is message:
        return cached[1], cached[2]
    chars = _content_text_len(message.content)
    tokens = _message_tokens_uncached(message)
    if len(_MESSAGE_METRICS) >= _MESSAGE_METRICS_MAX:
        _MESSAGE_METRICS.clear()
    _MESSAGE_METRICS[key] = (message, chars, tokens)
    return chars, tokens


def message_chars(message: AnyMessage) -> int:
    """单条消息的真实文本字符数（走缓存）。"""
    return _message_metrics(message)[0]


def total_chars(messages: list[AnyMessage]) -> int:
    """整批消息的字符总量。"""
    return sum(message_chars(m) for m in messages)


def _raw_estimate_tokens(text: str) -> int:
    """未校准的 token 估算：CJK 约 1 字/token，其余按 4 字符/token 上取整。"""
    if not text:
        return 0
    cjk = sum(
        1
        for char in text
        if "\u3400" <= char <= "\u9fff" or "\uf900" <= char <= "\ufaff"
    )
    # 非 CJK 部分向上取整：1–3 个字符也算 1 token；纯中文不应凭空多出 1。
    return cjk + (len(text) - cjk + 3) // 4


def estimate_tokens(text: str) -> int:
    """保守 token 估算，并用 provider usage 的 EWMA 比例校准。

    不引 tokenizer：这里要的是预算护栏，不是计费精确值；真正的 usage
    仍以 provider 回报为准。
    """
    raw = _raw_estimate_tokens(text)
    if raw <= 0:
        return 0
    with _CALIBRATION_LOCK:
        ratio = _CALIBRATION_RATIO
    return max(raw, int(raw * ratio))


def reset_token_calibration() -> None:
    """测试用：恢复默认估算比例。"""
    global _CALIBRATION_RATIO, _CALIBRATION_SAMPLES
    with _CALIBRATION_LOCK:
        _CALIBRATION_RATIO = 1.0
        _CALIBRATION_SAMPLES = 0


def calibration_ratio() -> float:
    """当前 token 校准比例（供诊断/测试观察）。"""
    with _CALIBRATION_LOCK:
        return _CALIBRATION_RATIO


def _usage_input_tokens(usage: Any) -> int:
    """从 dict 或对象形态的 usage 中取 `input_tokens`；非法值归零。"""
    if isinstance(usage, dict):
        value = usage.get("input_tokens")
    else:
        value = getattr(usage, "input_tokens", None)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def observe_usage(messages: list[AnyMessage], usage: Any) -> None:
    """用一次真实调用的 input_tokens 校准字符估算。

    只统计 messages 本身的原始估算（不含 tool schema overhead），避免和
    预算里的固定预留重复计算。**只计入最后一条 assistant 的推理**：发送
    载荷里更早的推理已被降为占位符，把本地全量推理算进去会让校准比例
    虚高、进而把预算压得过紧。比例夹在 [0.25, 4.0]，防止异常样本带偏。
    """
    actual = _usage_input_tokens(usage)
    if actual <= 0 or not messages:
        return
    last_reasoning = _last_reasoning_index(messages)
    raw = 0
    for index, message in enumerate(messages):
        raw += _raw_estimate_tokens(_content_text(message.content))
        if index == last_reasoning:
            raw += _raw_estimate_tokens(_reasoning_text(message))
    if raw <= 0:
        return
    ratio = min(4.0, max(0.25, actual / raw))
    global _CALIBRATION_RATIO, _CALIBRATION_SAMPLES
    with _CALIBRATION_LOCK:
        alpha = 0.2 if _CALIBRATION_SAMPLES else 1.0
        _CALIBRATION_RATIO = (
            _CALIBRATION_RATIO * (1 - alpha) + ratio * alpha
        )
        _CALIBRATION_SAMPLES += 1


def context_budget_for(settings: Any, role: str) -> ContextBudget:
    """按角色收紧全局预算；没有配置的 role 沿用全局值。"""
    base = settings.context_budget
    cap = ROLE_TOKEN_CAPS.get(role)
    max_tokens = int(base.max_tokens)
    max_chars = int(base.max_chars)
    if cap:
        if max_tokens <= 0 or max_tokens > cap:
            max_tokens = cap
        if max_chars > 0:
            max_chars = min(max_chars, cap)
    return ContextBudget(
        max_chars=max_chars,
        keep_recent=base.keep_recent,
        tool_chars=base.tool_chars,
        max_tokens=max_tokens,
        overhead_tokens=ROLE_SCHEMA_OVERHEAD.get(role, 0),
        reasoning_chars=base.reasoning_chars,
        retrieval_chars=base.retrieval_chars,
    )


def _content_text(content: Any) -> str:
    """把 content（字符串或 content blocks 列表）拼成纯文本，忽略非文本块。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content)


def _reasoning_text(message: AnyMessage) -> str:
    """取消息里 provider 暴露的推理文本；没有则返回空串。"""
    value = (getattr(message, "additional_kwargs", {}) or {}).get(
        "reasoning_content"
    )
    return str(value) if isinstance(value, str) else ""


def _with_reasoning(message: AnyMessage, text: str) -> AnyMessage:
    """返回替换了 `reasoning_content` 的消息副本，不改原对象。"""
    extra = dict(getattr(message, "additional_kwargs", {}) or {})
    extra["reasoning_content"] = text
    return message.model_copy(update={"additional_kwargs": extra})


def _last_reasoning_index(messages: list[AnyMessage]) -> int:
    """最后一条带推理的 assistant 下标；没有则返回 -1。"""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, AIMessage) and _reasoning_text(message):
            return index
    return -1


def _strip_old_reasoning(
    messages: list[AnyMessage],
) -> tuple[list[AnyMessage], int]:
    """把最近一条之前的 assistant 推理降为占位符。

    带 `tool_calls` 的 assistant 也参与：它的正文结构敏感，但推理同样是
    旧输入成本，不能因为它“不可截断正文”就整条保留推理。
    """
    last = _last_reasoning_index(messages)
    if last < 0:
        return list(messages), 0
    out: list[AnyMessage] = []
    changed = 0
    for index, message in enumerate(messages):
        if (
            index < last
            and isinstance(message, AIMessage)
            and _reasoning_text(message)
        ):
            out.append(_with_reasoning(message, _OLD_REASONING_PLACEHOLDER))
            changed += 1
        else:
            out.append(message)
    return out, changed


def _cap_reasoning(
    messages: list[AnyMessage], limit: int
) -> tuple[list[AnyMessage], bool]:
    """把最近一条推理截断到 `limit` 字符；`limit<=0` 表示不限制。"""
    if limit <= 0:
        return messages, False
    last = _last_reasoning_index(messages)
    if last < 0:
        return messages, False
    text = _reasoning_text(messages[last])
    if len(text) <= limit:
        return messages, False
    out = list(messages)
    out[last] = _with_reasoning(
        messages[last], text[:limit] + _REASONING_TRIM_NOTE
    )
    return out, True


def _message_tokens_uncached(message: AnyMessage) -> int:
    """单条消息的 token 估算，计入 thinking 模型的推理内容。"""
    total = estimate_tokens(_content_text(message.content))
    # thinking 模型的推理内容不在 content 里，但确实占输入预算。
    reasoning = _reasoning_text(message)
    if reasoning:
        total += estimate_tokens(reasoning)
    return total


def message_tokens(message: AnyMessage) -> int:
    """单条消息的估算 token 数（走缓存）。"""
    return _message_metrics(message)[1]


def total_tokens(messages: list[AnyMessage]) -> int:
    """整批消息的估算 token 总量。"""
    return sum(message_tokens(m) for m in messages)


def _over_budget(messages: list[AnyMessage], budget: ContextBudget) -> bool:
    """判断是否任一维度超预算；token 维度额外计入固定 schema 开销。"""
    if budget.max_chars > 0 and total_chars(messages) > budget.max_chars:
        return True
    return (
        budget.max_tokens > 0
        and total_tokens(messages) + max(0, budget.overhead_tokens)
        > budget.max_tokens
    )


def _omission_note(omitted: int) -> str:
    """生成截断说明；告知模型被省略的字符数，避免它误以为内容缺失。"""
    return f"\n…（此处省略 {omitted} 字符，内容已裁剪以控制上下文长度）"


def _truncate_blocks(blocks: list[Any], limit: int) -> list[Any]:
    """按顺序保留前 `limit` 个字符的文本，其余省略；非文本块原样保留。"""
    out: list[Any] = []
    remaining = limit
    omitted = 0
    truncated_at: int | None = None

    def keep_text(text: str, is_block: bool, block: Any) -> None:
        """按剩余预算追加文本或块，并累计省略长度。"""
        nonlocal remaining, omitted, truncated_at
        if remaining <= 0:
            omitted += len(text)
            return
        if len(text) <= remaining:
            out.append(block if is_block else text)
            remaining -= len(text)
            return
        kept = text[:remaining]
        if is_block:
            new_block = dict(block)
            new_block["text"] = kept
            out.append(new_block)
        else:
            out.append(kept)
        omitted += len(text) - remaining
        truncated_at = len(out) - 1
        remaining = 0

    for block in blocks:
        if isinstance(block, str):
            keep_text(block, False, block)
        elif isinstance(block, dict) and block.get("type") == "text":
            keep_text(str(block.get("text", "")), True, block)
        else:
            out.append(block)  # 图片等非文本块原样保留

    if omitted:
        note = _omission_note(omitted)
        if truncated_at is None:
            out.append(note)  # 恰好卡在块边界、没有可附着的文本块
        elif isinstance(out[truncated_at], str):
            out[truncated_at] += note
        else:
            patched = dict(out[truncated_at])
            patched["text"] = str(patched.get("text", "")) + note
            out[truncated_at] = patched
    return out


def _shorten(message: AnyMessage, limit: int) -> tuple[AnyMessage, bool]:
    """把超长的内容换成「开头 + 截断说明」。消息对象本身保留。"""
    content = message.content
    if isinstance(content, str):
        if len(content) <= limit:
            return message, False
        return message.model_copy(
            update={"content": content[:limit] + _omission_note(len(content) - limit)}
        ), True
    if isinstance(content, list):
        if _content_text_len(content) <= limit:
            return message, False
        return message.model_copy(update={"content": _truncate_blocks(content, limit)}), True
    return message, False


def _cap_single(message: AnyMessage, budget: ContextBudget) -> tuple[AnyMessage, bool]:
    """单条消息的绝对上限（只按字符预算时生效）。"""
    if budget.max_chars <= 0 or message_chars(message) <= budget.max_chars:
        return message, False
    return _shorten(message, budget.max_chars)


def _is_trimmable(message: AnyMessage) -> bool:
    """工具结果是大头；助手的长篇总结次之。

    带 tool_calls 的助手消息不动 —— 它的 content 通常很短，而且结构敏感。
    """
    if isinstance(message, ToolMessage):
        return True
    return isinstance(message, AIMessage) and not getattr(message, "tool_calls", None)


_RETRIEVAL_TOOL_NAMES = frozenset(
    {
        "search_code",
        "find_files",
        "memory_search",
        "library_search",
        "knowledge_read",
        "knowledge_search",
    }
)


def _is_retrieval(message: AnyMessage) -> bool:
    """是否检索类工具结果；这类结果需要更宽的字符预算保留证据。"""
    return (
        isinstance(message, ToolMessage)
        and str(getattr(message, "name", "") or "") in _RETRIEVAL_TOOL_NAMES
    )


def _limit_for(
    index: int, message: AnyMessage, cutoff: int, budget: ContextBudget
) -> int:
    """单条消息本轮使用的字符上限。"""
    if index >= cutoff:
        return budget.max_chars
    if budget.retrieval_chars > 0 and _is_retrieval(message):
        return budget.retrieval_chars
    return budget.tool_chars


_CONTEXT_ERROR_HINTS = (
    "context length",
    "context_length_exceeded",
    "maximum context",
    "too many tokens",
    "reduce the length",
    "prompt is too long",
)


def is_context_length_error(exc: BaseException) -> bool:
    """识别 provider 的“上下文超长”类错误（用于触发降档重试）。

    基于错误文本的启发式匹配，覆盖不同 provider 的措辞；不属于语义判定，
    只用于选择 `tighter_budget` 的降档路径。
    """
    text = f"{type(exc).__name__} {exc}".lower()
    return any(hint in text for hint in _CONTEXT_ERROR_HINTS)


def tighter_budget(budget: ContextBudget) -> ContextBudget:
    """context-length 400 后的降档预算。"""
    return ContextBudget(
        max_chars=max(1_000, budget.max_chars // 2)
        if budget.max_chars > 0
        else 0,
        max_tokens=max(1_000, budget.max_tokens // 2)
        if budget.max_tokens > 0
        else 0,
        keep_recent=max(2, budget.keep_recent // 2),
        tool_chars=max(100, budget.tool_chars // 2),
        overhead_tokens=max(0, budget.overhead_tokens // 2),
        reasoning_chars=(
            max(500, budget.reasoning_chars // 2)
            if budget.reasoning_chars > 0
            else 0
        ),
        retrieval_chars=(
            max(500, budget.retrieval_chars // 2)
            if budget.retrieval_chars > 0
            else 0
        ),
    )


def summarize_messages(
    messages: list[AnyMessage], *, max_chars: int = 1_500
) -> str:
    """从消息历史生成确定性压缩摘要（不调模型）。

    重点保留：用户目标、最近结论、最近工具动作。它不能替代完整历史，
    但能在裁剪掉旧工具结果后，让模型仍知道“之前做过什么/为什么”。
    """
    users: list[str] = []
    answers: list[str] = []
    actions: list[str] = []
    for message in messages:
        text = _content_text(message.content).strip()
        if isinstance(message, HumanMessage) and text:
            users.append(" ".join(text.split())[:300])
        elif (
            isinstance(message, AIMessage)
            and not getattr(message, "tool_calls", None)
            and text
        ):
            answers.append(" ".join(text.split())[:300])
        for call in getattr(message, "tool_calls", None) or []:
            name = str(call.get("name", ""))
            args = call.get("args") or {}
            target = (
                args.get("path")
                or args.get("command")
                or args.get("query")
                or ""
            )
            actions.append(f"{name}({str(target)[:120]})")

    parts: list[str] = []
    if users:
        parts.append("用户目标：" + " / ".join(users[-3:]))
    if answers:
        parts.append("最近结论：" + " / ".join(answers[-3:]))
    if actions:
        parts.append("最近工具动作：" + "；".join(actions[-12:]))
    summary = "\n".join(parts)
    if len(summary) > max_chars:
        summary = summary[:max_chars] + "…（摘要已截断）"
    return summary


def _escalate_trim(
    trimmed: list[AnyMessage],
    cutoff: int,
    budget: ContextBudget,
    report: TrimReport,
) -> None:
    """超预算时的第二阶段降档：从老到新依次压缩，直到回到预算内。"""
    report.escalated = True
    order = [*range(cutoff), *range(cutoff, len(trimmed))]
    for limit in (HARD_TOOL_CHARS, 120, 40, 0):
        for index in order:
            message = trimmed[index]
            if not _is_trimmable(message):
                continue
            new_message, changed = _shorten(message, limit)
            if changed:
                report.trimmed += 1
                trimmed[index] = new_message
        if not _over_budget(trimmed, budget):
            break


def trim_messages(
    messages: list[AnyMessage], budget: ContextBudget
) -> tuple[list[AnyMessage], TrimReport]:
    """返回裁剪后的消息列表与报告。原列表不会被就地修改。

    三阶段：
    0. 发送副本里把历史 assistant 的推理降为占位符，再给最近一条推理设上限
       —— provider 的 wire 本来也只保留最近一条推理，本地预算要跟它对齐；
    1. 老的 trimmable 消息降到 `tool_chars`；最近窗口只做单条上限；
    2. 如果总字符/估算 token 仍超预算，**最近窗口也参与降档**，
       从老到新依次降到 HARD/120/40/占位说明。消息结构始终保留。
    """
    report = TrimReport(
        before_chars=total_chars(messages),
        before_tokens=total_tokens(messages),
    )
    if not budget.enabled:
        report.after_chars = report.before_chars
        report.after_tokens = report.before_tokens
        return list(messages), report

    working, stripped = _strip_old_reasoning(messages)
    working, capped = _cap_reasoning(working, budget.reasoning_chars)
    report.reasoning_trimmed = stripped + int(capped)

    cutoff = max(0, len(working) - budget.keep_recent)
    trimmed: list[AnyMessage] = []

    for index, message in enumerate(working):
        if not _is_trimmable(message):
            trimmed.append(message)
            continue
        limit = _limit_for(index, message, cutoff, budget)
        if limit <= 0:
            trimmed.append(message)
            continue
        new_message, changed = _shorten(message, limit)
        report.trimmed += int(changed)
        trimmed.append(new_message)

    if _over_budget(trimmed, budget):
        _escalate_trim(trimmed, cutoff, budget, report)

    report.after_chars = total_chars(trimmed)
    report.after_tokens = total_tokens(trimmed)
    return trimmed, report
