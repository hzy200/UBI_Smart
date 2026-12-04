"""WSL 健康检查与熔断：连续传输失败时 fail fast，恢复后自动闭合。"""

from __future__ import annotations

import time
from typing import Any

import pytest

from ubismart.config import Settings
from ubismart.platform.concurrency import ResourceTimeout, SyncLeasePool
from ubismart.sandbox.wsl_exec import (
    ExecResult,
    WslSandbox,
    WslUnavailableError,
)


def _sandbox(**overrides: Any) -> WslSandbox:
    """构造短冷却的 WSL 沙箱，便于测试里快速等待熔断恢复。"""
    base = {
        "persistent_shell": False,
        "shell_timeout": 5,
        "wsl_breaker_failures": 3,
        "wsl_breaker_cooldown_s": 0.05,
        "wsl_breaker_max_cooldown_s": 0.1,
        "wsl_health_check_enabled": True,
        "wsl_health_ttl_s": 0,
        "wsl_health_timeout_s": 1,
    }
    base.update(overrides)
    return WslSandbox(Settings(_env_file=None, **base))


def _ok(stdout: str = "ok") -> ExecResult:
    """构造成功执行结果。"""
    return ExecResult(command="x", exit_code=0, stdout=stdout, stderr="", duration_ms=1)


def _failed(stderr: str = "boom") -> ExecResult:
    """构造非零退出的执行结果。"""
    return ExecResult(command="x", exit_code=1, stdout="", stderr=stderr, duration_ms=1)


def _raise(*_args: Any, **_kwargs: Any) -> ExecResult:
    """模拟 wsl.exe 不可用异常。"""
    raise WslUnavailableError("wsl.exe 不可用")


def test_transport_failures_open_the_breaker(monkeypatch) -> None:
    """连续传输失败达阈值即熔断，之后不再启动 wsl.exe 而是直接 fail fast。"""
    sandbox = _sandbox()
    calls = 0

    def boom(*args: Any, **kwargs: Any) -> ExecResult:
        """记录调用次数并抛出 WSL 不可用。"""
        nonlocal calls
        calls += 1
        raise WslUnavailableError("wsl.exe 不可用")

    monkeypatch.setattr(sandbox, "_exec", boom)

    for _ in range(3):
        with pytest.raises(WslUnavailableError):
            sandbox.run("true")

    assert sandbox.circuit_state() == "open"
    with pytest.raises(WslUnavailableError, match="熔断"):
        sandbox.run("true")
    # 熔断后不再启动新的 wsl.exe。
    assert calls == 3


def test_half_open_probe_is_released_when_the_slot_times_out(
    monkeypatch,
) -> None:
    """半开探测遇本地槽位超时后，不能永久卡在“恢复探测正在进行”。"""
    sandbox = _sandbox()

    def boom(*_args: Any, **_kwargs: Any) -> ExecResult:
        """模拟传输持续失败。"""
        raise WslUnavailableError("wsl.exe 不可用")

    monkeypatch.setattr(sandbox, "_exec", boom)
    for _ in range(3):
        with pytest.raises(WslUnavailableError):
            sandbox.run("true")
    assert sandbox.circuit_state() == "open"

    time.sleep(0.15)

    def slot_timeout(*_args: Any, **_kwargs: Any) -> ExecResult:
        """模拟本地并发槽位等待超时。"""
        raise ResourceTimeout("wsl", 10)

    monkeypatch.setattr(sandbox, "_exec", slot_timeout)
    with pytest.raises(ResourceTimeout):
        sandbox.run("true")
    assert sandbox._breaker_half_open is False

    monkeypatch.setattr(sandbox, "_exec", lambda *a, **k: _ok())
    assert sandbox.run("true").ok is True
    assert sandbox.circuit_state() == "closed"


def test_persistent_session_is_retried_after_cooldown(monkeypatch) -> None:
    """常驻会话一次异常只应临时降级，冷却后要重新尝试。"""
    sandbox = _sandbox(persistent_shell=True)
    session_calls = 0

    def flaky_session(*_args: Any, **_kwargs: Any) -> ExecResult:
        """首次抛会话异常，之后返回成功。"""
        nonlocal session_calls
        session_calls += 1
        if session_calls == 1:
            raise RuntimeError("session broke")
        return _ok("session")

    monkeypatch.setattr(sandbox, "_run_in_session", flaky_session)
    monkeypatch.setattr(sandbox, "_exec", lambda *a, **k: _ok("oneshot"))

    first = sandbox.run("true")
    assert first.stdout == "oneshot"
    assert sandbox._session_disabled is True

    # 固定 sleep 在满载 CI 上可能还没跨过冷却点；轮询到会话恢复。
    second = first
    for _ in range(20):
        second = sandbox.run("true")
        if second.stdout == "session":
            break
        time.sleep(0.02)

    assert second.stdout == "session"
    assert sandbox._session_disabled is False
    assert session_calls == 2


def test_normal_command_failures_do_not_open_the_breaker(monkeypatch) -> None:
    """命令非零退出是业务失败而非传输失败，不应触发熔断。"""
    sandbox = _sandbox()
    monkeypatch.setattr(sandbox, "_exec", lambda *a, **k: _failed("test failed"))

    for _ in range(10):
        assert sandbox.run("false").ok is False

    assert sandbox.circuit_state() == "closed"


def test_wsl_error_output_counts_as_a_transport_failure(monkeypatch) -> None:
    """stderr 里出现 WSL_E_* 错误码时也要按传输失败计入熔断。"""
    sandbox = _sandbox()
    monkeypatch.setattr(
        sandbox,
        "_exec",
        lambda *a, **k: _failed("WSL_E_DISTRO_NOT_FOUND"),
    )

    for _ in range(3):
        sandbox.run("true")

    assert sandbox.circuit_state() == "open"


def test_timeout_is_a_command_failure_not_a_transport_failure(monkeypatch) -> None:
    """命令超时（exit 124）只算命令失败，不应把 WSL 判为不可用。"""
    sandbox = _sandbox()
    monkeypatch.setattr(
        sandbox,
        "_exec",
        lambda *a, **k: ExecResult(
            command="x",
            exit_code=124,
            stdout="",
            stderr="",
            duration_ms=1,
            timed_out=True,
        ),
    )

    for _ in range(5):
        sandbox.run("sleep 10")

    assert sandbox.circuit_state() == "closed"


def test_half_open_probe_closes_the_breaker(monkeypatch) -> None:
    """冷却后的半开探测若成功，熔断器闭合、恢复正常执行。"""
    sandbox = _sandbox()
    calls = 0

    def flaky(*args: Any, **kwargs: Any) -> ExecResult:
        """前三次抛 WSL 不可用，之后成功。"""
        nonlocal calls
        calls += 1
        if calls <= 3:
            raise WslUnavailableError("wsl down")
        return _ok()

    monkeypatch.setattr(sandbox, "_exec", flaky)
    for _ in range(3):
        with pytest.raises(WslUnavailableError):
            sandbox.run("true")
    assert sandbox.circuit_state() == "open"

    time.sleep(0.2)
    assert sandbox.run("true").ok is True
    assert sandbox.circuit_state() == "closed"


def test_health_is_cached_and_force_reexecutes(monkeypatch) -> None:
    """健康检查在 TTL 内复用结果；force 时强制重探，失败返回 False。"""
    sandbox = _sandbox(wsl_health_ttl_s=60)
    calls = 0

    def healthy(*args: Any, **kwargs: Any) -> ExecResult:
        """返回健康探测标记并记录调用次数。"""
        nonlocal calls
        calls += 1
        return _ok("__AGENT_HEALTH_OK__")

    monkeypatch.setattr(sandbox, "_exec", healthy)

    assert sandbox.health() is True
    assert sandbox.health() is True
    assert calls == 1

    monkeypatch.setattr(sandbox, "_exec", _raise)
    assert sandbox.health(force=True) is False


def test_saturation_with_high_latency_lowers_the_limit() -> None:
    """观测窗口内延迟持续高于目标且接近饱和时，自适应下调并发上限。"""
    settings = Settings(
        _env_file=None,
        concurrency_wsl_adaptive=True,
        concurrency_wsl_min=2,
        concurrency_wsl_max=4,
        concurrency_wsl_target_ms=100,
        concurrency_wsl_latency_window=5,
    )
    pool = SyncLeasePool("wsl", 4)
    sandbox = WslSandbox(settings, slots=pool)
    leases = [pool.acquire(timeout=0.1) for _ in range(4)]
    slow = ExecResult(
        command="x", exit_code=0, stdout="", stderr="", duration_ms=1000
    )
    for _ in range(6):
        sandbox._observe_latency(slow)
    assert pool.limit == 3
    for lease in leases:
        lease.release()


def test_low_latency_recovers_toward_the_ceiling() -> None:
    """低延迟的观测结果让并发放宽，逐步回升直至上限。"""
    settings = Settings(
        _env_file=None,
        concurrency_wsl_adaptive=True,
        concurrency_wsl_min=2,
        concurrency_wsl_max=4,
        concurrency_wsl_target_ms=100,
        concurrency_wsl_latency_window=5,
    )
    pool = SyncLeasePool("wsl", 3)
    sandbox = WslSandbox(settings, slots=pool)
    sandbox._latencies = [10] * 5
    sandbox._latency_steps = 1
    leases = [pool.acquire(timeout=0.1) for _ in range(3)]
    fast = ExecResult(
        command="x", exit_code=0, stdout="", stderr="", duration_ms=10
    )
    sandbox._observe_latency(fast)
    assert pool.limit == 4
    for lease in leases:
        lease.release()


def test_health_disabled_never_runs_a_probe(monkeypatch) -> None:
    """关闭健康检查时永远不探测，直接视为可用。"""
    sandbox = _sandbox(wsl_health_check_enabled=False)

    def boom(*args: Any, **kwargs: Any) -> ExecResult:
        """健康检查关闭时若被探测即失败。"""
        raise AssertionError("不应该探测")

    monkeypatch.setattr(sandbox, "_exec", boom)
    assert sandbox.health(force=True) is True
