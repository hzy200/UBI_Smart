"""宿主 IO 线程池的生命周期。"""

from __future__ import annotations

import asyncio

from ubismart.platform.blocking import run_blocking, shutdown_host_executor


def test_shutdown_host_executor_allows_recreate() -> None:
    """退出阶段关闭线程池后，进程内仍能懒创建新池。"""
    assert asyncio.run(run_blocking(lambda: 1)) == 1

    shutdown_host_executor(wait=True)

    assert asyncio.run(run_blocking(lambda: 2)) == 2
