"""错误分类与节点级重试。"""

from __future__ import annotations

import asyncio

import pytest

from ubismart.session.recovery import (
    ENVIRONMENT,
    FATAL,
    SEMANTIC,
    TRANSIENT,
    classify_error,
    retry_async,
)


class _StatusError(RuntimeError):
    """带 HTTP 状态码的异常桩，用于错误分类。"""
    def __init__(self, status_code: int) -> None:
        """保存状态码并设置消息。"""
        super().__init__(f"http {status_code}")
        self.status_code = status_code


def test_timeouts_and_connection_errors_are_transient() -> None:
    """超时与连接重置属于可重试的瞬时错误。"""
    assert classify_error(TimeoutError("timed out")) == TRANSIENT
    assert classify_error(ConnectionError("reset")) == TRANSIENT


def test_http_429_and_5xx_are_transient() -> None:
    """限流 429 与服务端 5xx 都属于瞬时错误，退避后可重试。"""
    assert classify_error(_StatusError(429)) == TRANSIENT
    assert classify_error(_StatusError(503)) == TRANSIENT


def test_environment_errors_are_retryable_but_distinct() -> None:
    """环境类错误（如 WSL 不可用）可重试，但要单独分类以便更换处理策略。"""
    class WslUnavailableError(RuntimeError):
        """模拟 WSL 不可用的环境异常。"""
        pass

    assert classify_error(WslUnavailableError("wsl down")) == ENVIRONMENT


def test_context_length_is_semantic_and_value_errors_are_fatal() -> None:
    """上下文超长是语义问题（需裁剪而非重试），配置类 ValueError 直接判致命。"""
    assert (
        classify_error(RuntimeError("maximum context length exceeded"))
        == SEMANTIC
    )
    assert classify_error(ValueError("bad config")) == FATAL


def test_retry_async_recovers_from_a_transient_failure() -> None:
    """瞬时错误重试到成功：调用 3 次、上报 2 次重试、分类为 TRANSIENT。"""
    calls = 0
    retries: list[dict] = []

    async def operation() -> str:
        """前两次超时、第三次成功。"""
        nonlocal calls
        calls += 1
        if calls < 3:
            raise TimeoutError("timed out")
        return "ok"

    result = asyncio.run(
        retry_async(
            operation,
            attempts=3,
            base_delay=0,
            on_retry=retries.append,
            label="test",
        )
    )

    assert result == "ok"
    assert calls == 3
    assert [item["attempt"] for item in retries] == [1, 2]
    assert retries[0]["kind"] == TRANSIENT


def test_retry_async_does_not_retry_a_fatal_error() -> None:
    """致命错误原样抛出、只调用一次，不做无意义的重试。"""
    calls = 0

    async def operation() -> str:
        """始终抛配置错误，验证不重试。"""
        nonlocal calls
        calls += 1
        raise ValueError("bad config")

    with pytest.raises(ValueError):
        asyncio.run(
            retry_async(operation, attempts=3, base_delay=0)
        )

    assert calls == 1


def test_retry_async_stops_at_the_total_wait_budget() -> None:
    """总等待预算用尽即停止重试，即便还有剩余尝试次数。"""
    calls = 0

    async def operation() -> str:
        """始终超时，验证等待预算耗尽即停止。"""
        nonlocal calls
        calls += 1
        raise TimeoutError("timed out")

    # base=0.01s，第二次退避 0.02s，但总预算只有 0.015s：第一次重试后放弃。
    with pytest.raises(TimeoutError):
        asyncio.run(
            retry_async(
                operation,
                attempts=5,
                base_delay=0.01,
                max_total_wait=0.015,
            )
        )

    assert calls == 2


def test_cancelled_error_is_never_retried() -> None:
    """取消信号必须立即向上传播，绝不能被重试逻辑吞掉。"""
    calls = 0

    async def operation() -> str:
        """抛取消异常，验证从不重试。"""
        nonlocal calls
        calls += 1
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(retry_async(operation, attempts=3, base_delay=0))

    assert calls == 1
