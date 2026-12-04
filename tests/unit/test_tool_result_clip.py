"""大工具结果只回灌摘要，并落 artifact 供回读。"""

from __future__ import annotations

import asyncio

from ubismart.graph.nodes import tools as tools_module


def _ctx(writer=None):  # noqa: ANN001
    """构造最小工具依赖上下文。"""
    return tools_module._ToolDeps(
        tool_map={},
        delegate_runner=None,
        max_delegate_calls=0,
        max_concurrent_agents=1,
        max_concurrent_tools=1,
        journal=None,
        governor=None,
        artifact_writer=writer,
    )


def test_large_tool_result_is_clipped_and_written_to_artifact() -> None:
    """超大结果只回灌前缀，并在提示里给出 artifact 路径，供模型按需回读。

    断言截断位置（第 79 行在、第 80 行不在）是为了确认回灌内容确有上限，
    而不是把整份结果原样塞回上下文。
    """
    written: dict[str, str] = {}

    def writer(thread_id: str, call_id: str, text: str) -> str:
        """记录写入内容并返回固定 artifact 路径。"""
        written["thread"] = thread_id
        written["call"] = call_id
        written["text"] = text
        return ".agent/artifacts/tool-results/t/c.txt"

    text = "\n".join(f"line {index}" for index in range(200))
    out = asyncio.run(
        tools_module._clip_tool_text(
            _ctx(writer), "t", "c", "file_read", text
        )
    )

    assert "完整结果：.agent/artifacts/tool-results/t/c.txt" in out
    assert "line 79" in out
    assert "line 80" not in out
    assert written["text"] == text
    assert written["thread"] == "t"
    assert written["call"] == "c"


def test_large_tool_result_without_writer_explains_truncation() -> None:
    """没有 artifact 写入器时仍需明确告知已截断，并提示分段读取的办法。"""
    text = "x" * (tools_module.TOOL_TEXT_MAX_CHARS + 100)

    out = asyncio.run(
        tools_module._clip_tool_text(
            _ctx(), "t", "c", "shell_exec", text
        )
    )

    assert "已截断" in out
    assert "file_read offset/limit" in out
