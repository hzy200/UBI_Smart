"""共享工具循环的上下文预算。"""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from ubismart.agents.tool_loop import ToolOutcome, run_tool_loop
from ubismart.llm.context import ContextBudget


class _LLM:
    def __init__(self, responses: list[AIMessage]) -> None:
        self.responses = list(responses)
        self.calls = 0

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        self.calls += 1
        return self.responses.pop(0)


def _tool_call(index: int) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "file_read",
                "args": {"path": f"f{index}.py"},
                "id": f"c{index}",
            }
        ],
    )


def test_tool_loop_trimming_preserves_messages_and_pairing() -> None:
    llm = _LLM(
        [
            _tool_call(1),
            _tool_call(2),
            _tool_call(3),
            AIMessage(content="done"),
        ]
    )
    messages: list[Any] = [
        SystemMessage(content="system"),
        HumanMessage(content="task"),
    ]

    async def executor(
        name: str,
        call_id: str,
        args: dict[str, Any],
        round_index: int,
        index: int,
    ) -> ToolOutcome:
        return ToolOutcome(content="x" * 5_000, ok=True, duration_ms=1)

    result = asyncio.run(
        run_tool_loop(
            llm=llm,  # type: ignore[arg-type]
            messages=messages,
            config=None,
            max_rounds=4,
            timeout_s=0,
            max_tokens=0,
            cancel=None,
            executor=executor,
            max_concurrent_tools=1,
            retry_attempts=1,
            retry_base_delay=0,
            retry_max_delay=0,
            retry_max_total_wait=0,
            label="test",
            context_budget=ContextBudget(
                max_chars=2_000, keep_recent=1, tool_chars=100
            ),
        )
    )

    assert result.rounds == 4
    assert result.final_text == "done"
    assert result.trimmed_rounds > 0
    assert result.trimmed_chars > 0
    tool_messages = [
        message for message in messages if isinstance(message, ToolMessage)
    ]
    # 裁剪只截内容，不丢消息，也不破坏 tool_call 配对。
    assert len(tool_messages) == 3
    assert [message.tool_call_id for message in tool_messages] == [
        "c1",
        "c2",
        "c3",
    ]
    assert any(len(str(message.content)) < 5_000 for message in tool_messages)
    assert all(len(str(message.content)) <= 2_100 for message in tool_messages)
