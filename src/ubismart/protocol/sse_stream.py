"""SSE 心跳与响应头。

心跳用注释帧（`: keepalive`），前端解析器会忽略；它只用于让反代/浏览器
看到连接仍有数据，避免 60s 空闲超时。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import TypeVar

# 15s 远小于常见反代/浏览器的 60s 空闲阈值，留出抖动余量。
SSE_HEARTBEAT_INTERVAL_S = 15.0
SSE_HEARTBEAT_MS = int(SSE_HEARTBEAT_INTERVAL_S * 1000)

T = TypeVar("T", str, bytes)
_DONE = object()


def sse_headers(thread_id: str = "") -> dict[str, str]:
    """SSE 响应头：禁缓存/禁转换、关闭 nginx 缓冲，并回带 thread id。

    ``X-Accel-Buffering: no`` 让 nginx 不攒包，否则事件会被延迟到缓冲区满。
    """
    headers = {
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    if thread_id:
        headers["X-Thread-Id"] = thread_id
    return headers


async def _pump(source: AsyncIterator[T], queue: asyncio.Queue) -> None:
    """把源迭代器的产出搬进队列，并用哨兵标记正常结束。

    源抛出的异常不在这里处理，而是作为 ``(True, exc)`` 放入队列，由消费者
    在正确的上下文里重新抛出；``finally`` 保证无论成功或异常都投递结束哨兵，
    消费者不会永久等待。
    """
    try:
        async for item in source:
            await queue.put((False, item))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 交给消费者继续抛
        await queue.put((True, exc))
    finally:
        await queue.put((False, _DONE))


async def _with_heartbeat(
    source: AsyncIterator[T],
    heartbeat: T,
    interval_s: float,
) -> AsyncIterator[T]:
    """把源包装成“源事件 + 空闲心跳”的流。

    用独立 pump 任务把源与定时等待解耦：``wait_for`` 超时就发一帧心跳，
    源有数据则原样转发。队列设上限，防止消费者太慢时无限堆内存。
    """
    queue: asyncio.Queue = asyncio.Queue(maxsize=1_000)
    task = asyncio.create_task(_pump(source, queue))
    # 先让出一次事件循环，给 pump 任务一个运行机会：源的第一帧通常已经
    # 就绪，若不先让出，Windows 上 10ms 级的定时器可能在 pump 运行前
    # 先触发心跳，把真正的首帧挤到第二位。
    await asyncio.sleep(0)
    try:
        while True:
            try:
                # 首帧前也发心跳：冷启动/慢初始化可能超过代理或前端的
                # 空闲阈值；注释帧不会被解析成业务事件。
                failed, item = await asyncio.wait_for(
                    queue.get(), timeout=interval_s
                )
            except TimeoutError:
                yield heartbeat
                continue
            if failed:
                raise item
            if item is _DONE:
                return
            yield item
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task


def with_heartbeat(
    source: AsyncIterator[str],
    *,
    interval_s: float = SSE_HEARTBEAT_INTERVAL_S,
) -> AsyncIterator[str]:
    """文本版 SSE 心跳包装，心跳帧为注释格式 ``: keepalive``。"""
    return _with_heartbeat(source, ": keepalive\n\n", interval_s)


def with_heartbeat_bytes(
    source: AsyncIterator[bytes],
    *,
    interval_s: float = SSE_HEARTBEAT_INTERVAL_S,
) -> AsyncIterator[bytes]:
    """字节版 SSE 心跳包装，供直接写 ``StreamingResponse`` 的路径使用。"""
    return _with_heartbeat(source, b": keepalive\n\n", interval_s)
