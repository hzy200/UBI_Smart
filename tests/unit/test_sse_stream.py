"""SSE 心跳与响应头。

覆盖抗代理缓冲的响应头，以及静默期/冷启动时注入 keepalive 的心跳包装：
流不能因为长时间没有数据帧而被中间层或前端判定为空闲超时。
"""

from __future__ import annotations

import asyncio

import pytest

from ubismart.protocol.sse_stream import (
    sse_headers,
    with_heartbeat,
    with_heartbeat_bytes,
)


def test_sse_headers_disable_buffering_and_transforms() -> None:
    """响应头关闭缓冲与转换；带 thread 时附上线程标识，空则不附。"""
    headers = sse_headers("t1")
    assert headers["Cache-Control"] == "no-cache, no-transform"
    assert headers["X-Accel-Buffering"] == "no"
    assert headers["Connection"] == "keep-alive"
    assert headers["X-Thread-Id"] == "t1"
    assert "X-Thread-Id" not in sse_headers()


def test_heartbeat_is_emitted_during_silence() -> None:
    """两帧之间的静默期应插入 keepalive，且不影响真实帧的顺序。"""
    async def source():
        """产出两帧并在中间静默，用于验证静默期心跳。"""
        yield "data: one\n\n"
        await asyncio.sleep(0.05)
        yield "data: two\n\n"

    async def collect() -> list[str]:
        """收集带心跳包装后的全部输出片段。"""
        return [
            item
            async for item in with_heartbeat(source(), interval_s=0.01)
        ]

    items = asyncio.run(collect())
    assert items[0] == "data: one\n\n"
    assert items[-1] == "data: two\n\n"
    assert ": keepalive\n\n" in items


def test_heartbeat_is_emitted_before_the_first_frame() -> None:
    """冷启动/慢初始化时也要有心跳，避免代理/前端空闲超时。"""

    async def source():
        """延迟产出首帧，模拟冷启动/慢初始化。"""
        await asyncio.sleep(0.05)
        yield "data: first\n\n"

    async def collect() -> list[str]:
        """收集带心跳包装后的全部输出片段。"""
        return [
            item
            async for item in with_heartbeat(source(), interval_s=0.01)
        ]

    items = asyncio.run(collect())
    assert items[0] == ": keepalive\n\n"
    assert items[-1] == "data: first\n\n"


def test_byte_heartbeat_for_proxied_streams() -> None:
    """字节流版本同样会插入 keepalive，供经过代理的原始响应使用。"""
    async def source():
        """产出一帧后静默，模拟经过代理的字节流。"""
        yield b"data: one\n\n"
        await asyncio.sleep(0.05)

    async def collect() -> list[bytes]:
        """收集字节版心跳包装的全部输出片段。"""
        return [
            item
            async for item in with_heartbeat_bytes(
                source(), interval_s=0.01
            )
        ]

    items = asyncio.run(collect())
    assert items[0] == b"data: one\n\n"
    assert b": keepalive\n\n" in items


def test_heartbeat_propagates_source_errors() -> None:
    """源流抛出的异常要原样向上传播，不能被心跳包装吞掉。"""
    async def source():
        """产出一帧后抛错，验证异常透传。"""
        yield "data: one\n\n"
        raise RuntimeError("boom")

    async def collect() -> None:
        """消费带心跳包装的流以触发源异常。"""
        async for _ in with_heartbeat(source(), interval_s=0.01):
            pass

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(collect())
