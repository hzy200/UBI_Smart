"""消息文本提取与崩溃后悬空 tool_calls 的恢复。

覆盖 `protocol/messages.py` 的三类纯函数：`text_of` 统一把各种 content
形态拍平成字符串，`last_human_text` 在多轮累积历史里取最后一条人类消息，
`recover_dangling_tool_calls` 为崩溃时未应答的工具调用补「结果未知」占位，
避免 OpenAI 风格接口因 history 里缺 ToolMessage 而报错。
"""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from ubismart.protocol.messages import (
    last_human_text,
    recover_dangling_tool_calls,
    text_of,
    unanswered_tool_calls,
)


def test_text_of_string_content() -> None:
    """content 为普通字符串时原样返回。"""
    assert text_of(HumanMessage(content="hi")) == "hi"


def test_text_of_content_blocks() -> None:
    """content 为 text block 列表时按顺序拼接文本。"""
    message = AIMessage(content=[{"type": "text", "text": "a"}, {"type": "text", "text": "b"}])
    assert text_of(message) == "ab"


def test_text_of_list_of_strings() -> None:
    """content 为纯字符串列表时直接相连。"""
    assert text_of(AIMessage(content=["x", "y"])) == "xy"


def test_text_of_ignores_non_text_blocks() -> None:
    """非文本 block（如图片）被跳过，只取其中的字符串部分。"""
    message = AIMessage(content=[{"type": "image_url", "image_url": "..."}, "z"])
    assert text_of(message) == "z"


def test_text_of_missing_content() -> None:
    """对象没有 content 属性时返回空串，而不是抛异常。"""
    assert text_of(object()) == ""


# ---------------- last_human_text ----------------

def test_returns_most_recent_human_message() -> None:
    """回归：持久化会话里消息会跨轮次累积，取第一条会拿到上一轮的请求。"""
    messages = [
        HumanMessage(content="第一轮的问题"),
        AIMessage(content="第一轮的回答"),
        HumanMessage(content="第二轮的问题"),
    ]
    assert last_human_text(messages) == "第二轮的问题"


def test_single_turn_still_works() -> None:
    """只有一轮时取到的就是那条人类消息。"""
    assert last_human_text([HumanMessage(content="唯一的问题")]) == "唯一的问题"


def test_ignores_system_and_tool_messages() -> None:
    """只认 HumanMessage，system/ai/tool 消息不参与选取。"""
    messages = [
        SystemMessage(content="system"),
        HumanMessage(content="问题"),
        AIMessage(content=""),
        ToolMessage(content="结果", tool_call_id="1"),
    ]
    assert last_human_text(messages) == "问题"


def test_empty_when_no_human_message() -> None:
    """没有人类消息（或历史为空）时返回空串。"""
    assert last_human_text([SystemMessage(content="s")]) == ""
    assert last_human_text([]) == ""


# ---------------- 崩溃后的悬空 tool_calls ----------------

def _dangling(ids=("c1", "c2")):
    """构造带指定 tool_call id 的悬空 AI 消息。"""
    return AIMessage(
        content="",
        tool_calls=[
            {"name": "file_write", "args": {"path": "a.py"}, "id": call_id}
            for call_id in ids
        ],
    )


def test_recover_adds_a_placeholder_for_each_unanswered_call() -> None:
    """尾部工具批次里每个未应答调用都补一条「结果未知」的 ToolMessage。"""
    messages = [HumanMessage(content="改"), _dangling()]

    recovered = recover_dangling_tool_calls(messages)

    assert [item.tool_call_id for item in recovered] == ["c1", "c2"]
    assert all(item.artifact["interrupted"] for item in recovered)
    assert all("结果未知" in item.content for item in recovered)


def test_recover_only_fills_the_missing_calls() -> None:
    """已应答的 c1 不重复补，只补缺失的 c2。"""
    messages = [
        HumanMessage(content="改"),
        _dangling(),
        ToolMessage(content="已完成", tool_call_id="c1"),
    ]

    recovered = recover_dangling_tool_calls(messages)

    assert [item.tool_call_id for item in recovered] == ["c2"]


def test_unanswered_tool_calls_returns_full_call_metadata() -> None:
    """未应答调用返回完整元数据（id/name/args），供上层重建或重放。"""
    messages = [
        HumanMessage(content="装依赖"),
        _dangling(("c1", "c2")),
        ToolMessage(content="done", tool_call_id="c1"),
    ]

    pending = unanswered_tool_calls(messages)

    assert [call["id"] for call in pending] == ["c2"]
    assert pending[0]["name"] == "file_write"
    assert pending[0]["args"] == {"path": "a.py"}


def test_recover_does_not_guess_when_the_tail_is_not_a_tool_batch() -> None:
    """尾部不是工具批次（用户已另起一轮）时不臆测补占位，返回空。"""
    messages = [
        HumanMessage(content="改"),
        _dangling(),
        HumanMessage(content="算了，换个问题"),
    ]

    assert recover_dangling_tool_calls(messages) == []


def test_recover_is_a_noop_for_a_complete_history() -> None:
    """历史已完整（所有调用都有应答）时恢复为空操作。"""
    messages = [
        HumanMessage(content="改"),
        _dangling(("c1",)),
        ToolMessage(content="已完成", tool_call_id="c1"),
        AIMessage(content="做完了"),
    ]

    assert recover_dangling_tool_calls(messages) == []
