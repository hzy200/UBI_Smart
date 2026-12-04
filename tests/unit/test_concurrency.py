"""统一并发治理器：池上限、超时、优先级与配额回退。"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from ubismart.config import Settings
from ubismart.platform.concurrency import (
    AsyncLeasePool,
    ConcurrencyGovernor,
    ResourceTimeout,
    SyncLeasePool,
)
from ubismart.sandbox.wsl_exec import ExecResult, WslSandbox

# conftest 的 autouse 守卫会把 _exec 换成「一碰就炸」；这个用例要测槽位租约，
# 必须恢复真实的 _exec，只替换真正执行的 _exec_locked。
_REAL_EXEC = WslSandbox._exec


def test_async_pool_limits_and_times_out() -> None:
    """异步池容量为 1：占满后再 acquire 超时抛 ResourceTimeout，释放后可再取。"""
    async def scenario() -> None:
        """依次占满、超时与释放池槽位。"""
        pool = AsyncLeasePool("w", 1)
        first = await pool.acquire(timeout=0.1)
        with pytest.raises(ResourceTimeout):
            await pool.acquire(timeout=0.01)
        first.release()
        second = await pool.acquire(timeout=0.1)
        second.release()

    asyncio.run(scenario())


def test_async_pool_serves_higher_priority_first() -> None:
    """排队等待时按优先级唤醒：高优先级的 high 先于先到的 low 拿到槽位。"""
    async def scenario() -> list[str]:
        """排队两个不同优先级任务并返回获取顺序。"""
        pool = AsyncLeasePool("w", 1)
        held = await pool.acquire()
        order: list[str] = []

        async def waiter(priority: int, name: str) -> None:
            """按优先级申请槽位并把名称追加到顺序。"""
            async with pool.lease(priority=priority, timeout=1):
                order.append(name)

        low = asyncio.create_task(waiter(1, "low"))
        await asyncio.sleep(0)
        high = asyncio.create_task(waiter(10, "high"))
        await asyncio.sleep(0)
        held.release()
        await asyncio.gather(low, high)
        return order

    assert asyncio.run(scenario()) == ["high", "low"]


def test_raising_the_limit_wakes_waiters() -> None:
    """set_limit 提高上限后应唤醒此前阻塞的等待者，而不是让它继续等到超时。"""
    async def scenario() -> bool:
        """占满池后提高上限，验证等待者被唤醒。"""
        pool = AsyncLeasePool("w", 1)
        held = await pool.acquire()
        waiter = asyncio.create_task(pool.acquire(timeout=1))
        await asyncio.sleep(0)
        pool.set_limit(2)
        lease = await waiter
        lease.release()
        held.release()
        return True

    assert asyncio.run(scenario()) is True


def test_sync_pool_times_out() -> None:
    """同步池同样遵守容量：占满后再次 acquire 超时，释放后可复用。"""
    pool = SyncLeasePool("wsl", 1)
    lease = pool.acquire(timeout=0.1)
    with pytest.raises(ResourceTimeout):
        pool.acquire(timeout=0.01)
    lease.release()
    again = pool.acquire(timeout=0.1)
    again.release()


def test_reserved_slot_stays_available_for_probes() -> None:
    """预留位只给探针（reserved=True）：普通请求拿不到，但探针仍可获取。"""
    pool = SyncLeasePool("wsl", 2, reserve=1)
    normal = pool.acquire(timeout=0.1)

    with pytest.raises(ResourceTimeout):
        pool.acquire(timeout=0.01)

    probe = pool.acquire(timeout=0.1, reserved=True)
    probe.release()
    normal.release()


def test_reserve_cannot_starve_normal_capacity() -> None:
    """预留数超过总容量时被钳到 0，保证普通请求至少能拿到一个槽位。"""
    pool = SyncLeasePool("wsl", 1, reserve=5)
    assert pool.reserve == 0
    lease = pool.acquire(timeout=0.1)
    lease.release()


def test_release_is_idempotent() -> None:
    """重复 release 不会多还槽位（否则并发上限会被悄悄放大）。"""
    pool = SyncLeasePool("wsl", 1)
    lease = pool.acquire(timeout=0.1)
    lease.release()
    lease.release()
    again = pool.acquire(timeout=0.1)
    again.release()


def test_governor_uses_legacy_limits_when_new_ones_are_unset() -> None:
    """新版并发配置为 0（未设）时，回退到各模块的旧上限字段。"""
    settings = Settings(
        _env_file=None,
        concurrency_workers=0,
        orchestrator_max_concurrent_workers=3,
        concurrency_wsl=0,
        sandbox_max_concurrent_commands=5,
        concurrency_tools=0,
        max_concurrent_tools=2,
        concurrency_llm_per_provider=2,
        concurrency_llm_global=4,
    )
    governor = ConcurrencyGovernor(settings)

    assert governor.worker.limit == 3
    assert governor.wsl.limit == 5
    assert governor.tool.limit == 2
    assert governor.llm_pool("deepseek").limit == 2
    assert governor.llm_global.limit == 4


def test_governor_new_limits_win() -> None:
    """新版并发配置非 0 时优先于旧字段。"""
    settings = Settings(
        _env_file=None,
        concurrency_workers=6,
        orchestrator_max_concurrent_workers=3,
        concurrency_wsl=7,
    )
    governor = ConcurrencyGovernor(settings)

    assert governor.worker.limit == 6
    assert governor.wsl.limit == 7


def test_runtimes_can_share_one_process_governor() -> None:
    """Web 多会话必须共用一套池，否则 WSL/LLM 上限会按会话数相乘。"""
    from ubismart.runtime import AgentRuntime

    settings = Settings(_env_file=None, concurrency_wsl=3)
    governor = ConcurrencyGovernor(settings)
    first = AgentRuntime(settings, workspace="/tmp/ws-a", governor=governor)
    second = AgentRuntime(settings, workspace="/tmp/ws-b", governor=governor)

    assert first.concurrency is second.concurrency
    assert first._sandbox._slots is governor.wsl
    assert second._sandbox._slots is governor.wsl


def test_shared_governor_caps_total_wsl_concurrency(monkeypatch) -> None:
    """两个 runtime/沙箱共享 governor 时，总并发不能翻倍。"""
    settings = Settings(
        _env_file=None,
        concurrency_wsl=3,
        concurrency_wsl_adaptive=False,
        persistent_shell=False,
        wsl_workspace="/ws",
    )
    governor = ConcurrencyGovernor(settings)
    first = WslSandbox(settings, slots=governor.wsl)
    second = WslSandbox(settings, slots=governor.wsl)

    active = 0
    peak = 0
    lock = threading.Lock()

    def fake_exec_locked(
        self, script, *, wall, command="", capture_limit=0
    ):  # noqa: ANN001
        """记录并发峰值并模拟耗时执行。"""
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return ExecResult(
            command=command, exit_code=0, stdout="ok", stderr="", duration_ms=50
        )

    # 替换 _exec_locked 而不是 _exec：槽位租约在 _exec 里，必须保留。
    monkeypatch.setattr(WslSandbox, "_exec", _REAL_EXEC)
    monkeypatch.setattr(WslSandbox, "_exec_locked", fake_exec_locked)

    def one(index: int) -> ExecResult:
        """交替使用两个沙箱执行命令。"""
        sandbox = first if index % 2 else second
        return sandbox.run("echo", timeout=10)

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(one, range(16)))

    assert len(results) == 16
    assert all(result.ok for result in results)
    assert 1 <= peak <= governor.wsl.limit
