"""宿主/WSL 阻塞调用的专用线程池。

`asyncio.to_thread` 用的是事件循环的默认 executor。WSL 沙箱的调用在
线程里**阻塞等待** `wsl` 资源槽位，多个 worker 并发时这些等待线程会把
默认池占满，连带审计、journal、artifact 等无关的 `to_thread` 一起排队。

这里给宿主 IO 一个独立的有界池：池大小刻意大于 WSL 并发上限，等待槽位
的线程不会挤占默认池。任务仍在事件循环外执行，控制面不会被阻塞。
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

T = TypeVar("T")

# WSL 默认并发上限是 8；留出余量给排队等待与轻量文件/审计 IO。
_HOST_IO_WORKERS = 16
_executor: ThreadPoolExecutor | None = None
_lock = threading.Lock()


def host_executor() -> ThreadPoolExecutor:
    """返回进程级宿主 IO 线程池（懒创建）。"""
    global _executor
    with _lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=_HOST_IO_WORKERS,
                thread_name_prefix="ubismart-host-io",
            )
        return _executor


async def run_blocking(
    fn: Callable[..., T], /, *args: Any, **kwargs: Any
) -> T:
    """在宿主 IO 池里执行同步函数，并复制当前 contextvars。"""
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    return await loop.run_in_executor(
        host_executor(),
        ctx.run,
        functools.partial(fn, *args, **kwargs),
    )
