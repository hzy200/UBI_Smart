"""进程兜底：spawn 执行、超时杀进程、异常回传。"""

from __future__ import annotations

import os
import time

import pytest

from ubismart.platform.process_runner import (
    ProcessError,
    ProcessTimeout,
    configure_process_runner,
    run_in_process,
)


def _echo(value: str) -> str:
    """返回带进程 id 的回显，用于验证在子进程执行。"""
    return f"{value}:{os.getpid()}"


def _sleepy(seconds: float) -> str:
    """休眠指定秒数后返回 done。"""
    time.sleep(seconds)
    return "done"


def _boom() -> str:
    """抛出 ValueError 模拟子进程失败。"""
    raise ValueError("child failed")


def test_run_in_process_returns_child_result() -> None:
    """任务在子进程执行：能拿到返回值，且 PID 与父进程不同。"""
    result = run_in_process(_echo, ("x",), timeout_s=10)

    assert result.startswith("x:")
    assert result.split(":")[1] != str(os.getpid())


def test_run_in_process_kills_a_hung_child() -> None:
    """超过超时仍未返回的子进程被终止，并抛 ProcessTimeout。"""
    with pytest.raises(ProcessTimeout):
        run_in_process(_sleepy, (5.0,), timeout_s=0.2)


def test_child_exception_is_returned_as_process_error() -> None:
    """子进程内的异常被包装成 ProcessError 回传，保留原始信息。"""
    with pytest.raises(ProcessError, match="child failed"):
        run_in_process(_boom, timeout_s=10)


def test_start_failure_releases_the_slot() -> None:
    """不可 pickle 的任务启动失败后，槽位必须归还，不能永久饱和。"""
    configure_process_runner(max_concurrent=1)
    try:
        with pytest.raises(ProcessError, match="启动失败"):
            run_in_process(lambda: 1, timeout_s=1)
        # 若信号量泄漏，这里会等满 5s 后抛 ProcessBusy。
        assert run_in_process(abs, (-1,), timeout_s=5) == 1
    finally:
        configure_process_runner(max_concurrent=2)
