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
    return DeepSeekChatOpenAI(
        model="deepseek-flash",
        api_key="test-key",
        base_url="http://127.0.0.1:9",
    )


def test_request_payload_includes_reasoning_content() -> None:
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
    model = _model()
    payload = model._get_request_payload(
        [HumanMessage(content="hi"), AIMessage(content="短回答")]
    )
    assert payload["messages"][1]["reasoning_content"] == " "


def test_non_thinking_model_does_not_add_reasoning() -> None:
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
    model = _model()
    chunk = model._convert_chunk_to_generation_chunk(
        {"choices": [{"delta": {"reasoning_content": "思考中"}}]},
        AIMessageChunk,
        None,
    )
    assert chunk is not None
    assert chunk.message.additional_kwargs["reasoning_content"] == "思考中"


def test_create_chat_result_captures_reasoning() -> None:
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
    class _Fake(DeepSeekChatOpenAI):
        def _generate(
            self,
            messages: list[Any],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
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
