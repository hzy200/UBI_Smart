"""thinking 模式 reasoning_content 必须原样回传。"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_openai import ChatOpenAI

from ubismart.llm.deepseek import (
    _FULL_REASONING_KEY,
    DeepSeekChatOpenAI,
)


def _model() -> DeepSeekChatOpenAI:
    """构造使用假 base_url 的 thinking 模式模型，避免真实网络请求。"""
    return DeepSeekChatOpenAI(
        model="deepseek-flash",
        api_key="test-key",
        base_url="http://127.0.0.1:9",
    )


def test_request_payload_includes_reasoning_content() -> None:
    """thinking 模式下，历史助手的 reasoning_content 要随请求回传。"""
    model = _model()
    assistant = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "先读文件"},
        tool_calls=[
            {
                "id": "call-1",
                "name": "file_read",
                "args": {"path": "run.py"},
                "type": "tool_call",
            }
        ],
    )
    payload = model._get_request_payload(
        [HumanMessage(content="读取 run.py"), assistant]
    )
    assert payload["messages"][1]["role"] == "assistant"
    assert payload["messages"][1]["reasoning_content"] == "先读文件"


def test_older_reasoning_is_replaced_with_placeholder() -> None:
    """较早轮次的推理用占位符替代，只保留最近一条的完整思考。"""
    model = _model()
    older = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "旧推理" * 100},
    )
    latest = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "最新推理"},
    )
    payload = model._get_request_payload(
        [HumanMessage(content="hi"), older, latest]
    )

    # 历史推理不再整段回传；字段仍在（thinking 模式要求）。
    assert payload["messages"][1]["reasoning_content"] == " "
    assert payload["messages"][2]["reasoning_content"] == "最新推理"


def test_thinking_model_fills_placeholder_for_missing_reasoning() -> None:
    """thinking 模式下缺推理字段的助手消息补占位符，保持字段契约。"""
    model = _model()
    payload = model._get_request_payload(
        [HumanMessage(content="hi"), AIMessage(content="短回答")]
    )
    assert payload["messages"][1]["reasoning_content"] == " "


def test_non_thinking_model_does_not_add_reasoning() -> None:
    """非 thinking 模型不应凭空添加 reasoning 字段。"""
    model = DeepSeekChatOpenAI(
        model="deepseek-chat",
        api_key="test-key",
        base_url="https://api.deepseek.com",
    )
    payload = model._get_request_payload(
        [HumanMessage(content="hi"), AIMessage(content="短回答")]
    )
    assert "reasoning_content" not in payload["messages"][1]


def test_streaming_chunk_keeps_reasoning_for_ui() -> None:
    """流式增量里的思考内容保留在 chunk 上，供前端实时展示。"""
    model = _model()
    chunk = model._convert_chunk_to_generation_chunk(
        {"choices": [{"delta": {"reasoning_content": "思考中"}}]},
        AIMessageChunk,
        None,
    )
    assert chunk is not None
    assert chunk.message.additional_kwargs["reasoning_content"] == "思考中"


def test_create_chat_result_captures_reasoning() -> None:
    """非流式响应里的 reasoning_content 被收进消息的 additional_kwargs。"""
    model = _model()
    result = model._create_chat_result(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "ok",
                        "reasoning_content": "完整思考",
                    },
                    "finish_reason": "stop",
                }
            ]
        }
    )
    message = result.generations[0].message
    assert isinstance(message, AIMessage)
    assert message.additional_kwargs["reasoning_content"] == "完整思考"


def test_stream_stamps_full_reasoning_on_last_chunk() -> None:
    """流式结束时把拼接后的完整思考盖到最后一帧，便于落库。"""
    model = _model()

    def fake_stream(
        self: Any,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        *,
        stream_usage: bool | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        """以两段增量替换 _stream，模拟分片返回的思考内容。"""
        for text in ("甲", "乙"):
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="", additional_kwargs={"reasoning_content": text}
                )
            )

    with patch.object(ChatOpenAI, "_stream", fake_stream):
        chunks = list(model._stream([]))
    assert chunks[0].message.additional_kwargs["reasoning_content"] == "甲"
    assert _FULL_REASONING_KEY not in chunks[0].message.additional_kwargs
    assert chunks[-1].message.additional_kwargs[_FULL_REASONING_KEY] == "甲乙"


def test_promote_full_reasoning() -> None:
    """把内部完整思考键提升为对外 reasoning_content，并清掉内部键。"""
    message = AIMessage(
        content="",
        additional_kwargs={
            "reasoning_content": "第一段",
            _FULL_REASONING_KEY: "完整思考",
        },
    )
    promoted = DeepSeekChatOpenAI._promote_full_reasoning(message)
    assert promoted.additional_kwargs["reasoning_content"] == "完整思考"
    assert _FULL_REASONING_KEY not in promoted.additional_kwargs


def test_invoke_attaches_full_reasoning() -> None:
    """同步 invoke 返回前也做一次完整思考提升，行为与流式一致。"""
    class _Fake(DeepSeekChatOpenAI):
        """覆盖 _generate 返回带完整思考键的同步结果的模型桩。"""
        def _generate(
            self,
            messages: list[Any],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            """返回单条带 _FULL_REASONING_KEY 的同步生成结果。"""
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="done",
                            additional_kwargs={
                                _FULL_REASONING_KEY: "同步思考"
                            },
                        )
                    )
                ]
            )

    model = _Fake(
        model="deepseek-flash",
        api_key="test-key",
        base_url="http://127.0.0.1:9",
        streaming=False,
    )
    result = model.invoke([HumanMessage(content="hi")])
    assert isinstance(result, AIMessage)
    assert result.additional_kwargs["reasoning_content"] == "同步思考"
