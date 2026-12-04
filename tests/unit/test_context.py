"""上下文裁剪。

最重要的是那条不变量：**只截断内容，绝不丢弃消息**。
丢消息会破坏 tool_calls ↔ tool_call_id 配对，下一轮 API 直接报错 ——
这是 W2 踩过并专门立过不变量的坑。
"""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from ubismart.config import Settings
from ubismart.llm.context import (
    HARD_TOOL_CHARS,
    ContextBudget,
    calibration_ratio,
    context_budget_for,
    estimate_tokens,
    is_context_length_error,
    message_chars,
    message_tokens,
    observe_usage,
    reset_token_calibration,
    summarize_messages,
    tighter_budget,
    total_chars,
    total_tokens,
    trim_messages,
)

BUDGET = ContextBudget(max_chars=2_000, keep_recent=4, tool_chars=100)


def _tool_call(call_id: str, content: str = "") -> AIMessage:
    """构造一条带工具调用的 AIMessage。"""
    return AIMessage(
        content=content,
        tool_calls=[{"name": "shell_exec", "args": {}, "id": call_id}],
    )


def _tool_result(call_id: str, size: int) -> ToolMessage:
    """构造指定大小的工具结果消息。"""
    return ToolMessage(content="x" * size, tool_call_id=call_id, name="shell_exec")


def _history(pairs: int, size: int = 5_000) -> list:
    """构造多轮工具调用与结果的历史消息。"""
    messages: list = [HumanMessage(content="开始")]
    for i in range(pairs):
        messages.append(_tool_call(f"call-{i}"))
        messages.append(_tool_result(f"call-{i}", size))
    return messages


# ---------------- 不变量 ----------------


def test_never_drops_messages() -> None:
    """裁剪后消息总数不变——这是整条不变量的根。"""
    messages = _history(6)
    trimmed, _ = trim_messages(messages, BUDGET)
    assert len(trimmed) == len(messages)


def test_preserves_message_types_and_order() -> None:
    """裁剪不改变消息类型序列与顺序。"""
    messages = _history(6)
    trimmed, _ = trim_messages(messages, BUDGET)
    assert [type(m).__name__ for m in trimmed] == [type(m).__name__ for m in messages]


def test_preserves_tool_call_pairing() -> None:
    """裁剪后每个 tool_call 仍然有对应的 tool_call_id 消息。"""
    messages = _history(6)
    trimmed, _ = trim_messages(messages, BUDGET)

    pending: list[str] = []
    for message in trimmed:
        for call in getattr(message, "tool_calls", None) or []:
            pending.append(call["id"])
        if isinstance(message, ToolMessage):
            assert message.tool_call_id in pending
            pending.remove(message.tool_call_id)
    assert pending == []


def test_does_not_mutate_the_original_list() -> None:
    """裁剪返回新列表，原列表内容保持原样。"""
    messages = _history(4)
    original = [m.content for m in messages]
    trim_messages(messages, BUDGET)
    assert [m.content for m in messages] == original


# ---------------- 何时不裁 ----------------


def test_disabled_budget_is_a_noop() -> None:
    """预算为 0 视为关闭，不做任何裁剪。"""
    messages = _history(6)
    trimmed, report = trim_messages(messages, ContextBudget(max_chars=0))
    assert trimmed == messages
    assert not report.changed


def test_short_history_is_untouched_when_it_fits() -> None:
    """短历史装得进总预算时完全不动 —— 但「短」不等于免检，见下面的超预算用例。"""
    messages = _history(1, size=100)
    trimmed, report = trim_messages(messages, BUDGET)
    assert [m.content for m in trimmed] == [m.content for m in messages]
    assert not report.changed


def test_recent_window_is_checked_against_total_budget() -> None:
    """最近窗口不再免检：总量超预算时它也会被降档。

    旧实现只裁 `keep_recent` 之外的消息，于是「历史很短但每条都很大」时
    裁剪报告显示没动，请求却照样超过模型上下文上限。
    """
    messages = _history(2, size=5_000)
    trimmed, report = trim_messages(messages, BUDGET)
    assert report.changed
    assert report.after_chars <= BUDGET.max_chars + 200
    assert len(trimmed) == len(messages)


def test_small_messages_are_untouched() -> None:
    """内容很小且总预算充裕时，内容原样保留。"""
    messages = _history(6, size=10)
    roomy = ContextBudget(max_chars=10_000_000, keep_recent=1, tool_chars=100)
    trimmed, _ = trim_messages(messages, roomy)
    assert [m.content for m in trimmed] == [m.content for m in messages]


# ---------------- 裁剪行为 ----------------


def test_recent_window_is_never_trimmed() -> None:
    """最近的消息不参与常规裁剪（tool_chars）—— 那是模型刚拿到的工具结果。

    用装得进**总预算**的消息：常规裁剪（`tool_chars`）不碰最近窗口；
    只有总量仍超预算时才会降档，那由下面的用例单独守。
    """
    messages = _history(6, size=500)
    roomy = ContextBudget(max_chars=100_000, keep_recent=4, tool_chars=100)
    trimmed, _ = trim_messages(messages, roomy)
    recent = roomy.keep_recent
    for original, result in zip(messages[-recent:], trimmed[-recent:], strict=True):
        assert original.content == result.content


def test_a_single_message_that_dwarfs_the_budget_is_capped() -> None:
    """一条消息吃掉整个预算也要被截 —— 最近窗口不参与常规裁剪，但挡不住这个。

    `file_read` 的 limit 一度没有上界，一次能读进 2MB；那条消息属于最近窗口，
    任何裁剪都碰不到它，于是原样进了请求。后果不是变慢，而是超长请求直接 400。
    """
    messages = _history(2, size=50_000)
    trimmed, report = trim_messages(messages, BUDGET)

    recent = trimmed[-BUDGET.keep_recent :]
    # +100 是截断说明本身的长度（`_shorten` 把说明拼在正文后面）
    assert all(message_chars(m) <= BUDGET.max_chars + 100 for m in recent)
    assert report.changed
    assert report.after_chars <= report.before_chars


def test_a_recent_message_within_the_budget_is_untouched() -> None:
    """反向守着：装得进总预算的最近消息不能被上面的兜底误伤。"""
    messages = _history(6, size=500)
    roomy = ContextBudget(max_chars=100_000, keep_recent=4, tool_chars=100)
    trimmed, _ = trim_messages(messages, roomy)
    assert [m.content for m in trimmed[-roomy.keep_recent :]] == [
        m.content for m in messages[-roomy.keep_recent :]
    ]


def test_old_tool_results_are_shortened() -> None:
    """历史里的旧工具结果被截短并带「已裁剪」标记。"""
    messages = _history(6)
    trimmed, report = trim_messages(messages, BUDGET)
    assert report.changed
    assert report.trimmed > 0
    assert report.after_chars < report.before_chars
    assert "已裁剪" in trimmed[2].content


def test_truncation_keeps_the_head_of_the_content() -> None:
    """保留开头：定位信息通常在前几行。"""
    message = ToolMessage(content="HEADER\n" + "y" * 5_000, tool_call_id="c", name="t")
    messages = [HumanMessage(content="x")] * 5 + [message]
    tight = ContextBudget(max_chars=100, keep_recent=1, tool_chars=50)
    trimmed, _ = trim_messages(messages, tight)
    assert trimmed[-1].content.startswith("HEADER")


def test_assistant_summary_is_trimmed_but_tool_calls_are_not() -> None:
    """助手长文本可裁剪，但带 tool_calls 的消息结构不被动。"""
    long_summary = AIMessage(content="z" * 5_000)
    with_calls = _tool_call("c1", content="short")
    messages = [HumanMessage(content="x")] * 5 + [long_summary, with_calls]
    tight = ContextBudget(max_chars=100, keep_recent=1, tool_chars=50)
    trimmed, _ = trim_messages(messages, tight)

    assert "已裁剪" in trimmed[-2].content
    # 带 tool_calls 的消息内容短且结构敏感，不该动
    assert trimmed[-1].content == "short"
    assert trimmed[-1].tool_calls == with_calls.tool_calls


def test_escalates_when_soft_limit_is_not_enough() -> None:
    """降档到硬上限才对 —— 否则裁剪完仍然超预算，等于没裁。"""
    messages = _history(20, size=10_000)
    tight = ContextBudget(max_chars=1_000, keep_recent=2, tool_chars=5_000)
    trimmed, report = trim_messages(messages, tight)

    assert report.escalated
    old_tools = [m for m in trimmed[2:-2] if isinstance(m, ToolMessage)]
    assert old_tools
    assert all(len(m.content) <= HARD_TOOL_CHARS + 100 for m in old_tools)


def test_report_is_accurate() -> None:
    """裁剪报告的 before/after 字符数与实际统计一致。"""
    messages = _history(6)
    trimmed, report = trim_messages(messages, BUDGET)
    assert report.before_chars == total_chars(messages)
    assert report.after_chars == total_chars(trimmed)
    assert report.after_chars < report.before_chars


def test_system_message_at_the_front_is_untouched() -> None:
    """开头的系统提示永不裁剪。"""
    messages = [SystemMessage(content="s" * 5_000)] + _history(6)
    trimmed, _ = trim_messages(messages, BUDGET)
    assert trimmed[0].content == "s" * 5_000


def test_non_string_content_does_not_crash() -> None:
    """结构化（list）内容也不会让裁剪崩溃，且消息数不变。"""
    message = AIMessage(content=[{"type": "text", "text": "x" * 5_000}])
    messages = [HumanMessage(content="q")] * 5 + [message]
    tight = ContextBudget(max_chars=100, keep_recent=1, tool_chars=50)
    trimmed, _ = trim_messages(messages, tight)
    assert len(trimmed) == len(messages)


# ---------------- content blocks ----------------


def _blocks(*blocks: dict) -> AIMessage:
    """构造内容为块列表的 AIMessage。"""
    return AIMessage(content=list(blocks))


def test_total_chars_counts_text_blocks_not_repr() -> None:
    """字符预算要按真实文本算，不能按 list 的 repr 长度（会虚高）。"""
    assert total_chars([_blocks({"type": "text", "text": "abcd"})]) == 4


def test_block_content_is_trimmed() -> None:
    """块内容的超长文本必须被裁剪 —— 否则裁剪不变量在块内容下失效。"""
    target = _blocks({"type": "text", "text": "H" * 5_000})
    messages = [HumanMessage(content="q")] * 5 + [target, HumanMessage(content="tail")]
    tight = ContextBudget(max_chars=100, keep_recent=1, tool_chars=50)
    trimmed, report = trim_messages(messages, tight)

    content = trimmed[-2].content
    assert isinstance(content, list)
    text = content[0]["text"]
    assert text.startswith("H")
    assert len(text) < 5_000
    assert "已裁剪" in text
    assert report.changed


def test_block_content_keeps_non_text_blocks() -> None:
    """非文本块（图片等）要原样保留：裁剪只针对文本。"""
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    target = _blocks({"type": "text", "text": "x" * 5_000}, image)
    messages = [HumanMessage(content="q")] * 5 + [target, HumanMessage(content="tail")]
    tight = ContextBudget(max_chars=100, keep_recent=1, tool_chars=50)
    trimmed, _ = trim_messages(messages, tight)

    assert image in trimmed[-2].content


def test_short_block_content_is_untouched() -> None:
    """预算充裕时，短块内容不做修改。"""
    target = _blocks({"type": "text", "text": "short"})
    messages = [HumanMessage(content="q")] * 5 + [target, HumanMessage(content="tail")]
    roomy = ContextBudget(max_chars=10_000_000, keep_recent=1, tool_chars=100)
    trimmed, report = trim_messages(messages, roomy)
    assert trimmed[-2].content == target.content
    assert not report.changed


# ---------------- token 预算 ----------------


def test_estimate_tokens_is_conservative_for_cjk() -> None:
    """token 估算偏保守：中文按 1 字/token，英文按 4 字符/token。"""
    assert estimate_tokens("") == 0
    # 中文按 1 字/token，英文按 4 字符/token
    assert estimate_tokens("你好世界") == 4
    assert estimate_tokens("abcdefgh") == 2


def test_role_budgets_are_tighter_than_global() -> None:
    """各节点角色预算比全局更紧，respond 不占用工具 schema 预留。"""
    settings = Settings(
        _env_file=None,
        context_max_chars=60_000,
        context_max_tokens=80_000,
    )

    explore = context_budget_for(settings, "explore")
    act = context_budget_for(settings, "act")
    respond = context_budget_for(settings, "respond")

    assert explore.max_tokens == 30_000
    assert explore.max_chars == 30_000
    assert act.max_tokens == 60_000
    assert act.max_chars == 60_000
    assert respond.max_tokens == 20_000
    assert respond.max_chars == 20_000
    assert act.overhead_tokens == 1_500
    assert respond.overhead_tokens == 0


def test_token_budget_counts_tool_schema_overhead() -> None:
    """token 预算把工具 schema 的固定开销也算进去。"""
    messages = [ToolMessage(content="x" * 400, tool_call_id="c1")]
    budget = ContextBudget(
        max_chars=0,
        max_tokens=150,
        keep_recent=1,
        tool_chars=10,
        overhead_tokens=100,
    )

    trimmed, report = trim_messages(messages, budget)

    assert report.changed
    assert total_tokens(trimmed) < total_tokens(messages)


def test_observe_usage_calibrates_estimate() -> None:
    """用真实 usage 校准估算比例，后续 estimate 采用校准系数。"""
    reset_token_calibration()
    messages = [HumanMessage(content="abcdefgh")]  # 原始估算 2 tokens

    observe_usage(messages, {"input_tokens": 8})

    assert calibration_ratio() == 4.0
    assert estimate_tokens("abcdefgh") == 8
    reset_token_calibration()


def test_message_tokens_include_reasoning_content() -> None:
    """推理内容（reasoning_content）也要计入 token 估算。"""
    message = AIMessage(
        content="ok",
        additional_kwargs={"reasoning_content": "你好世界"},
    )
    assert message_tokens(message) == estimate_tokens("ok") + 4


def test_token_budget_trims_even_when_chars_fit() -> None:
    """字符预算放得下、token 预算放不下时也要裁 —— 两个预算各自生效。"""
    messages = _history(6, size=500)
    tight = ContextBudget(max_chars=0, max_tokens=200, keep_recent=2, tool_chars=50)
    trimmed, report = trim_messages(messages, tight)
    assert report.changed
    assert total_tokens(trimmed) <= 200
    assert len(trimmed) == len(messages)


def test_report_contains_token_counts() -> None:
    """裁剪报告附带裁剪前后的 token 计数。"""
    messages = _history(2)
    _, report = trim_messages(messages, BUDGET)
    assert report.before_tokens == total_tokens(messages)
    assert report.after_tokens > 0
    assert report.before_tokens >= report.after_tokens


# ---------------- 400 降档 ----------------


def test_context_length_error_is_detected() -> None:
    """识别上下文超限类 400，而普通限流错误不算。"""
    assert is_context_length_error(RuntimeError("Error code: 400 - context_length_exceeded"))
    assert is_context_length_error(ValueError("prompt is too long"))
    assert not is_context_length_error(RuntimeError("rate limit exceeded"))


def test_tighter_budget_halves_everything() -> None:
    """遇到 400 降档时，所有预算维度减半。"""
    tight = tighter_budget(
        ContextBudget(max_chars=10_000, max_tokens=8_000, keep_recent=10, tool_chars=1_000)
    )
    assert tight.max_chars == 5_000
    assert tight.max_tokens == 4_000
    assert tight.keep_recent == 5
    assert tight.tool_chars == 500


# ---------------- 摘要 ----------------


def test_summarize_messages_keeps_goal_and_recent_actions() -> None:
    """摘要把目标、最近动作与工具调用都保留下来。"""
    messages = [
        HumanMessage(content="给折扣加一个上限"),
        _tool_call("c1"),
        _tool_result("c1", 0),
        AIMessage(content="已定位 discount.py"),
    ]
    summary = summarize_messages(messages)
    assert "给折扣加一个上限" in summary
    assert "已定位 discount.py" in summary
    assert "shell_exec" in summary


def test_summarize_messages_is_empty_without_content() -> None:
    """空历史生成的摘要为空串。"""
    assert summarize_messages([]) == ""


# ---------------- 增量指标缓存 ----------------


def test_message_metrics_are_cached_per_object(monkeypatch) -> None:
    """同一消息对象重复求 token/字符不应重复扫描内容。"""
    import ubismart.llm.context as context

    calls: list[str] = []

    def fake_estimate(text: str) -> int:
        """记录文本并返回长度作为估算 token。"""
        calls.append(text)
        return len(text)

    monkeypatch.setattr(context, "estimate_tokens", fake_estimate)
    context._MESSAGE_METRICS.clear()

    message = HumanMessage(content="hello")
    tokens = context.message_tokens(message)
    assert context.message_tokens(message) == tokens
    assert context.message_chars(message) == len("hello")
    assert calls == ["hello"]


def test_message_metrics_cache_is_bounded() -> None:
    """指标缓存有容量上限，不会随消息对象无限增长。"""
    import ubismart.llm.context as context

    context._MESSAGE_METRICS.clear()
    for index in range(context._MESSAGE_METRICS_MAX + 10):
        context.message_tokens(HumanMessage(content=f"m{index}"))
    assert len(context._MESSAGE_METRICS) <= context._MESSAGE_METRICS_MAX


def _reasoning_ai(
    content: str,
    reasoning: str,
    *,
    tool_call_id: str = "",
) -> AIMessage:
    """构造带 reasoning_content 的 assistant 消息（可选 tool_calls）。"""
    tool_calls = (
        [{"name": "shell_exec", "args": {}, "id": tool_call_id}]
        if tool_call_id
        else []
    )
    return AIMessage(
        content=content,
        tool_calls=tool_calls,
        additional_kwargs={"reasoning_content": reasoning},
    )


def test_old_reasoning_is_replaced_in_sent_view_only() -> None:
    """历史推理降为占位符，最近一条保留；原消息不被修改。"""
    messages = [
        _reasoning_ai("first", "r" * 5_000),
        HumanMessage(content="继续"),
        _reasoning_ai("last", "recent reasoning"),
    ]
    budget = ContextBudget(
        max_chars=10_000_000,
        keep_recent=4,
        tool_chars=100,
        reasoning_chars=0,
    )

    trimmed, report = trim_messages(messages, budget)

    assert trimmed[0].additional_kwargs["reasoning_content"] == " "
    assert trimmed[2].additional_kwargs["reasoning_content"] == "recent reasoning"
    assert messages[0].additional_kwargs["reasoning_content"] == "r" * 5_000
    assert report.reasoning_trimmed == 1


def test_old_tool_call_reasoning_is_also_stripped() -> None:
    """带 tool_calls 的旧 assistant 也降推理，但正文结构保持不变。"""
    messages = [
        _reasoning_ai("", "old tool reasoning", tool_call_id="c1"),
        ToolMessage(content="ok", tool_call_id="c1", name="shell_exec"),
        _reasoning_ai("done", "new reasoning"),
    ]
    budget = ContextBudget(max_chars=10_000_000, keep_recent=4, tool_chars=100)

    trimmed, report = trim_messages(messages, budget)

    assert trimmed[0].additional_kwargs["reasoning_content"] == " "
    assert trimmed[0].tool_calls[0]["id"] == "c1"
    assert trimmed[2].additional_kwargs["reasoning_content"] == "new reasoning"
    assert report.reasoning_trimmed == 1


def test_latest_reasoning_is_capped_and_budget_converges() -> None:
    """最近一条推理过长时截断，裁剪后的 token 估算应低于裁剪前。"""
    messages = [_reasoning_ai("answer", "r" * 5_000)]
    budget = ContextBudget(
        max_chars=100_000,
        max_tokens=500,
        keep_recent=4,
        tool_chars=100,
        reasoning_chars=200,
    )

    trimmed, report = trim_messages(messages, budget)
    kept = trimmed[0].additional_kwargs["reasoning_content"]

    assert len(kept) <= 200 + len("\n…（推理已裁剪）")
    assert report.reasoning_trimmed == 1
    assert total_tokens(trimmed) < total_tokens(messages)


def test_tighter_budget_halves_reasoning_cap() -> None:
    """降档预算同步收紧推理上限。"""
    budget = ContextBudget(reasoning_chars=8_000)
    assert tighter_budget(budget).reasoning_chars == 4_000


def test_retrieval_tools_get_a_wider_char_budget() -> None:
    """检索类工具结果按 retrieval_chars 保留证据，其它工具仍按 tool_chars。"""
    messages = [
        ToolMessage(
            content="r" * 5_000, tool_call_id="c1", name="library_search"
        ),
        ToolMessage(
            content="s" * 5_000, tool_call_id="c2", name="shell_exec"
        ),
        HumanMessage(content="最新一轮"),
    ]
    budget = ContextBudget(
        max_chars=100_000,
        keep_recent=1,
        tool_chars=100,
        retrieval_chars=3_000,
    )

    trimmed, _report = trim_messages(messages, budget)

    assert len(trimmed[0].content) > 2_000
    assert len(trimmed[1].content) <= 200
