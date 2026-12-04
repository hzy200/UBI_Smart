"""可选语义核对与严格证据模式（RFC-0013 P3）。"""

from __future__ import annotations

import asyncio

from langchain_core.messages import HumanMessage, ToolMessage

from ubismart.graph.answer_checks import (
    AnswerSupport,
    evidence_excerpt,
    judge_answer,
    judge_note,
)


def test_evidence_excerpt_collects_tool_messages_and_handoff() -> None:
    """证据摘录汇总工具消息、handoff 与 worker 摘要。"""
    state = {
        "messages": [
            HumanMessage(content="问题"),
            ToolMessage(content="src/a.py:1: 事实", tool_call_id="c1"),
        ],
        "orchestration_handoff": {"tasks": [{"task_id": "t1"}]},
        "worker_brief": "worker 摘要",
    }

    text = evidence_excerpt(state, limit=2_000)

    assert "用户请求" in text
    assert "问题" in text
    assert "src/a.py:1: 事实" in text
    assert "t1" in text
    assert "worker 摘要" in text


def test_evidence_excerpt_is_bounded() -> None:
    """证据摘录受 limit 限制。"""
    state = {"messages": [ToolMessage(content="x" * 100, tool_call_id="c1")]}

    assert len(evidence_excerpt(state, limit=20)) == 20


def test_judge_note_limits_and_formats() -> None:
    """核对提示过滤空项、区分两类并限制长度。"""
    note = judge_note(
        {
            "unsupported": ["a", "", "b" * 500],
            "contradicted": ["c"],
        }
    )

    assert "语义核对" in note
    assert "- a" in note
    assert "- c" in note
    assert "缺少证据支持" in note
    assert "与证据矛盾" in note
    assert len(note) < 1_000


def test_judge_note_honors_min_score() -> None:
    """校准阈值只影响“整体分数偏低”的提示，不改变断言列表。"""
    low = judge_note({"score": 40}, min_score=60)
    assert "整体支持分数偏低" in low
    assert "40/100" in low
    assert judge_note({"score": 80}, min_score=60) == ""


def test_evidence_excerpt_keeps_question_and_plan_under_tiny_limit() -> None:
    """证据再长也要保留用户请求与计划，只截工具证据。"""
    state = {
        "messages": [
            HumanMessage(content="解释折扣逻辑"),
            ToolMessage(content="x" * 10_000, tool_call_id="c1"),
        ],
        "plan": ["定位折扣入口", "解释计算流程"],
    }

    text = evidence_excerpt(state, limit=120)

    assert "用户请求" in text
    assert "解释折扣逻辑" in text
    assert "当前计划" in text
    assert len(text) <= 120


def test_judge_answer_returns_structured_result() -> None:
    """judge_answer 走 json_mode 并返回结构化结果。"""
    class _Structured:
        """返回预置 unsupported 结论的结构化输出桩。"""

        async def ainvoke(self, messages, config=None):  # noqa: ANN001
            """直接返回固定的结构化核对结果。"""
            return AnswerSupport(
                score=35,
                unsupported=["编造的结论"],
                contradicted=["与证据相反的结论"],
            )

    class _LLM:
        """断言调用 json_mode 并返回结构化桩的 LLM 桩。"""

        def with_structured_output(self, schema, **kwargs):  # noqa: ANN001
            """校验调用方式为 json_mode 后返回结构化桩。"""
            assert kwargs.get("method") == "json_mode"
            return _Structured()

    result = asyncio.run(
        judge_answer(
            _LLM(),
            "答复",
            "证据",
            None,
            question="解释折扣",
            attempts=1,
        )
    )

    assert result["score"] == 35
    assert result["unsupported"] == ["编造的结论"]
    assert result["contradicted"] == ["与证据相反的结论"]


def test_judge_answer_includes_question_in_prompt() -> None:
    """用户请求会进入核对提示，用于判断答复是否切题。"""
    captured: list[str] = []

    class _Structured:
        """记录提示内容并返回空核对结果的结构化桩。"""

        async def ainvoke(self, messages, config=None):  # noqa: ANN001
            """收集所有消息文本后返回空结果。"""
            captured.extend(str(message.content) for message in messages)
            return AnswerSupport()

    class _LLM:
        """返回记录型结构化桩的 LLM 桩。"""

        def with_structured_output(self, schema, **kwargs):  # noqa: ANN001
            """不关心调用方式，直接返回结构化桩。"""
            return _Structured()

    asyncio.run(
        judge_answer(
            _LLM(),
            "答复",
            "证据",
            None,
            question="解释折扣逻辑",
            attempts=1,
        )
    )

    assert any("解释折扣逻辑" in text for text in captured)


def test_judge_answer_returns_empty_on_error_or_empty_evidence() -> None:
    """出错或证据为空时返回空结果。"""
    class _Boom:
        """调用即抛 RuntimeError 的结构化输出桩。"""

        async def ainvoke(self, messages, config=None):  # noqa: ANN001
            """模拟模型调用失败。"""
            raise RuntimeError("boom")

    class _LLM:
        """返回会抛错的结构化输出桩的 LLM 桩。"""

        def with_structured_output(self, schema, **kwargs):  # noqa: ANN001
            """返回会抛错的结构化输出桩。"""
            return _Boom()

    assert asyncio.run(judge_answer(_LLM(), "答复", "证据", None, attempts=1)) == {}
    assert asyncio.run(judge_answer(_LLM(), "答复", "", None, attempts=1)) == {}
