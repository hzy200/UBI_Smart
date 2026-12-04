"""统一并发治理。

之前 worker、WSL 命令、主 agent 工具、LLM 调用各自维护一套限制：
高层的任务优先级传不到下层，某一层饱和时上层仍在继续准入。

这里把限制收成命名资源池：

- `worker`：编排 worker；
- `tool`：主 agent 只读工具并发；
- `wsl`：所有 `wsl.exe` 进程（同步，供线程池中的沙箱调用）；
- `llm:<provider>` / `llm:global`：LLM 调用并发。

异步池用优先级堆（数字越大越先拿到槽位），所有 acquire 都要求调用方
自行传超时；同步池只做 FIFO + 超时（WSL 命令很短，优先级收益有限）。

设计约束：异步池的所有状态变更都发生在事件循环线程内，且临界区不含
`await`，因此不需要 `asyncio.Lock`。
"""

from __future__ import annotations

import asyncio
import heapq
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any

from ubismart.platform.observability import inc


class ResourceTimeout(RuntimeError):
    """在给定时间内没有拿到资源槽位。"""

    def __init__(self, pool: str, wait_ms: int) -> None:
        """记录超时的资源池名与已等待毫秒数。"""
        super().__init__(
            f"等待 {pool} 资源槽位超时（已等待 {wait_ms}ms）"
        )
        self.pool = pool
        self.wait_ms = wait_ms


class ResourceExhausted(ResourceTimeout):
    """等待队列已满：快速失败，不把等待者继续堆进内存。"""

    def __init__(self, pool: str) -> None:
        """复用超时基类，消息改为等待队列已满。"""
        super().__init__(pool, 0)
        self.args = (f"{pool} 等待队列已满，拒绝继续排队",)


@dataclass(slots=True)
class PoolStats:
    """资源池某一时刻的快照，供 `/metrics`、健康检查与测试观察。"""

    name: str
    limit: int
    in_flight: int
    queue_depth: int
    total_acquired: int
    total_timeouts: int
    total_wait_ms: int
    max_wait_ms: int

    def as_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的 dict；平均等待按成功获取次数摊分。"""
        return {
            "name": self.name,
            "limit": self.limit,
            "in_flight": self.in_flight,
            "queue_depth": self.queue_depth,
            "total_acquired": self.total_acquired,
            "total_timeouts": self.total_timeouts,
            "avg_wait_ms": (
                int(self.total_wait_ms / self.total_acquired)
                if self.total_acquired
                else 0
            ),
            "max_wait_ms": self.max_wait_ms,
        }


class Lease:
    """一次已获得的资源槽位。重复 release 是幂等的。"""

    __slots__ = ("_pool", "_released", "wait_ms")

    def __init__(self, pool: AsyncLeasePool | SyncLeasePool, wait_ms: int) -> None:
        """记录所属资源池与本次获取的等待耗时。"""
        self._pool = pool
        self._released = False
        self.wait_ms = wait_ms

    def release(self) -> None:
        """幂等释放槽位；重复调用不再归还。"""
        if self._released:
            return
        self._released = True
        self._pool._release()

    def __enter__(self) -> Lease:
        """进入 with 块并返回自身。"""
        return self

    def __exit__(self, *_exc: object) -> None:
        """离开 with 块时释放槽位。"""
        self.release()

    async def __aenter__(self) -> Lease:
        """进入 async with 块并返回自身。"""
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """离开 async with 块时释放槽位。"""
        self.release()


@dataclass(order=True)
class _Waiter:
    """优先级堆里的一个等待者；`sort_key` 越小越先出堆。

    键为 `(-priority, seq)`：优先级数字越大越靠前，同优先级按到达顺序
    稳定排序，避免插队。
    """

    sort_key: tuple[int, int]
    future: asyncio.Future[Any] = field(compare=False)
    granted: bool = field(default=False, compare=False)
    cancelled: bool = field(default=False, compare=False)


class AsyncLeasePool:
    """事件循环内的优先级资源池；`limit<=0` 表示不限。"""

    def __init__(
        self, name: str, limit: int, *, max_waiters: int = 0
    ) -> None:
        """初始化优先级资源池与统计计数；max_waiters=0 表示不限。"""
        self.name = name
        self.limit = max(0, int(limit or 0))
        # 0 = 不限制（兼容旧调用）；生产 ConcurrencyGovernor 会传有界值。
        self.max_waiters = max(0, int(max_waiters or 0))
        self.in_flight = 0
        self._waiters: list[_Waiter] = []
        self._seq = 0
        self._total_acquired = 0
        self._total_timeouts = 0
        self._total_wait_ms = 0
        self._max_wait_ms = 0

    def _note_wait(self, wait_ms: int) -> None:
        """累计成功获取次数、总等待与最大等待毫秒。"""
        self._total_acquired += 1
        self._total_wait_ms += wait_ms
        self._max_wait_ms = max(self._max_wait_ms, wait_ms)

    def _grant_waiters(self) -> None:
        """在有空闲槽位时按优先级出堆授权，直到再次饱和或队列为空。"""
        while self._waiters:
            if self.limit > 0 and self.in_flight >= self.limit:
                return
            waiter = heapq.heappop(self._waiters)
            if waiter.cancelled or waiter.future.done():
                continue
            self.in_flight += 1
            waiter.granted = True
            waiter.future.set_result(None)

    async def acquire(
        self, *, priority: int = 0, timeout: float | None = None
    ) -> Lease:
        """获取一个槽位；`priority` 越大越优先，`timeout` 到期抛 `ResourceTimeout`。

        有空闲槽位时同步返回；否则入优先级堆等待。等待队列超过 `max_waiters`
        时立即抛 `ResourceExhausted`，不把等待者继续堆进内存。
        """
        started = time.monotonic()
        if self.limit <= 0 or self.in_flight < self.limit:
            self.in_flight += 1
            wait_ms = int((time.monotonic() - started) * 1000)
            self._note_wait(wait_ms)
            return Lease(self, wait_ms)

        if self.max_waiters and len(self._waiters) >= self.max_waiters:
            inc("agent_lease_waiters_rejected_total", {"pool": self.name})
            raise ResourceExhausted(self.name)

        self._seq += 1
        waiter = _Waiter(
            sort_key=(-int(priority), self._seq),
            future=asyncio.get_running_loop().create_future(),
        )
        heapq.heappush(self._waiters, waiter)
        try:
            await asyncio.wait_for(waiter.future, timeout=timeout)
        except TimeoutError:
            waiter.cancelled = True
            if waiter.granted:
                # 授权与超时同时发生：槽位已经转给我们，必须立刻归还。
                self.in_flight = max(0, self.in_flight - 1)
                self._grant_waiters()
            wait_ms = int((time.monotonic() - started) * 1000)
            self._total_timeouts += 1
            raise ResourceTimeout(self.name, wait_ms) from None
        except asyncio.CancelledError:
            waiter.cancelled = True
            if waiter.granted:
                self.in_flight = max(0, self.in_flight - 1)
                self._grant_waiters()
            raise
        wait_ms = int((time.monotonic() - started) * 1000)
        self._note_wait(wait_ms)
        return Lease(self, wait_ms)

    def _release(self) -> None:
        """归还槽位并尝试唤醒等待者；`Lease` 保证只调用一次。"""
        self.in_flight = max(0, self.in_flight - 1)
        self._grant_waiters()

    def set_limit(self, limit: int) -> None:
        """调整上限；调高时立即唤醒等待者，调低不抢占在飞任务。"""
        self.limit = max(0, int(limit or 0))
        self._grant_waiters()

    @asynccontextmanager
    async def lease(
        self, *, priority: int = 0, timeout: float | None = None
    ) -> AsyncIterator[Lease]:
        """`async with` 形式的 acquire/release，退出时自动归还槽位。"""
        lease = await self.acquire(priority=priority, timeout=timeout)
        try:
            yield lease
        finally:
            lease.release()

    def snapshot(self) -> PoolStats:
        """返回当前计数快照（在事件循环线程内读取，无锁）。"""
        return PoolStats(
            name=self.name,
            limit=self.limit,
            in_flight=self.in_flight,
            queue_depth=len(self._waiters),
            total_acquired=self._total_acquired,
            total_timeouts=self._total_timeouts,
            total_wait_ms=self._total_wait_ms,
            max_wait_ms=self._max_wait_ms,
        )


class SyncLeasePool:
    """线程池里的资源池（WSL 命令）；`limit<=0` 表示不限。

    `reserve` 给探测/健康检查保留槽位：普通命令最多用 `limit-reserve` 个，
    保留槽只允许 `reserved=True` 的请求使用，避免长命令把探针一起堵死。
    """

    def __init__(self, name: str, limit: int, *, reserve: int = 0) -> None:
        """初始化线程池资源池，保留槽不会把普通容量压到 0。"""
        self.name = name
        self.limit = max(0, int(limit or 0))
        # 保留槽不能把普通容量压到 0。
        self.reserve = (
            min(max(0, int(reserve or 0)), max(0, self.limit - 1))
            if self.limit > 0
            else 0
        )
        self.in_flight = 0
        self._waiters = 0
        self._total_acquired = 0
        self._total_timeouts = 0
        self._total_wait_ms = 0
        self._max_wait_ms = 0
        self._cond = threading.Condition()

    def acquire(
        self, *, timeout: float | None = None, reserved: bool = False
    ) -> Lease:
        """阻塞获取一个槽位；`timeout=None` 表示无限等待。

        FIFO 语义：所有等待者共用同一 `Condition`，释放时 `notify_all` 后
        由醒来的线程重新竞争，不做严格排队，够短命令使用。
        """
        started = time.monotonic()
        deadline = (
            started + timeout if timeout is not None else None
        )
        with self._cond:
            while True:
                capacity = self.limit - (0 if reserved else self.reserve)
                if self.limit <= 0 or self.in_flight < capacity:
                    self.in_flight += 1
                    wait_ms = int((time.monotonic() - started) * 1000)
                    self._total_acquired += 1
                    self._total_wait_ms += wait_ms
                    self._max_wait_ms = max(self._max_wait_ms, wait_ms)
                    return Lease(self, wait_ms)
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        wait_ms = int((time.monotonic() - started) * 1000)
                        self._total_timeouts += 1
                        raise ResourceTimeout(self.name, wait_ms)
                    self._waiters += 1
                    try:
                        self._cond.wait(remaining)
                    finally:
                        self._waiters -= 1
                else:
                    self._waiters += 1
                    try:
                        self._cond.wait()
                    finally:
                        self._waiters -= 1

    def _release(self) -> None:
        """归还槽位并唤醒所有等待者重新竞争。"""
        with self._cond:
            self.in_flight = max(0, self.in_flight - 1)
            self._cond.notify_all()

    def set_limit(self, limit: int) -> None:
        """调整上限；调低不抢占在飞命令，调高/释放时唤醒等待者。"""
        with self._cond:
            self.limit = max(0, int(limit or 0))
            if self.limit > 0:
                self.reserve = min(self.reserve, max(0, self.limit - 1))
            else:
                self.reserve = 0
            self._cond.notify_all()

    @contextmanager
    def lease(
        self, *, timeout: float | None = None, reserved: bool = False
    ) -> Iterator[Lease]:
        """`with` 形式的 acquire/release，退出（含异常）时自动归还槽位。"""
        lease = self.acquire(timeout=timeout, reserved=reserved)
        try:
            yield lease
        finally:
            lease.release()

    def snapshot(self) -> PoolStats:
        """在持有条件锁时读取计数，保证与释放/唤醒不撕裂。"""
        with self._cond:
            return PoolStats(
                name=self.name,
                limit=self.limit,
                in_flight=self.in_flight,
                queue_depth=self._waiters,
                total_acquired=self._total_acquired,
                total_timeouts=self._total_timeouts,
                total_wait_ms=self._total_wait_ms,
                max_wait_ms=self._max_wait_ms,
            )


class ConcurrencyGovernor:
    """一次运行共享的资源池集合。"""

    def __init__(self, settings: Any) -> None:
        """从 settings 读取各池上限；缺失字段按内置默认值回退。

        兼容新旧配置名（如 `concurrency_workers` 与
        `orchestrator_max_concurrent_workers`），任一时以先命中的非零值为准。
        """
        self.settings = settings
        workers = int(
            getattr(settings, "concurrency_workers", 0)
            or getattr(settings, "orchestrator_max_concurrent_workers", 4)
            or 1
        )
        tools = int(
            getattr(settings, "concurrency_tools", 0)
            or getattr(settings, "max_concurrent_tools", 4)
            or 1
        )
        wsl = int(
            getattr(settings, "concurrency_wsl", 0)
            or getattr(settings, "sandbox_max_concurrent_commands", 0)
            or 0
        )
        llm_provider = int(
            getattr(settings, "concurrency_llm_per_provider", 4) or 4
        )
        llm_global = int(
            getattr(settings, "concurrency_llm_global", 6) or 6
        )
        max_waiters = int(
            getattr(settings, "concurrency_max_waiters", 128) or 0
        )
        self.worker = AsyncLeasePool(
            "worker", workers, max_waiters=max_waiters
        )
        self.tool = AsyncLeasePool(
            "tool", tools, max_waiters=max_waiters
        )
        self.wsl = SyncLeasePool(
            "wsl",
            wsl,
            reserve=int(
                getattr(settings, "concurrency_wsl_reserve", 1) or 0
            ),
        )
        # 全局上限不得低于单 provider 上限，否则 provider 池永远拿不满。
        self.llm_global = AsyncLeasePool(
            "llm:global",
            max(llm_global, llm_provider),
            max_waiters=max_waiters,
        )
        self._llm_provider_limit = max(1, llm_provider)
        self._llm_pools: dict[str, AsyncLeasePool] = {}

    def llm_pool(self, provider: str) -> AsyncLeasePool:
        """按需为 provider 创建单池（懒创建并缓存在 `_llm_pools`）。"""
        pool = self._llm_pools.get(provider)
        if pool is None:
            pool = AsyncLeasePool(
                f"llm:{provider}",
                self._llm_provider_limit,
                max_waiters=int(
                    getattr(self.settings, "concurrency_max_waiters", 128)
                    or 0
                ),
            )
            self._llm_pools[provider] = pool
        return pool

    def snapshot(self) -> list[dict[str, Any]]:
        """汇总全部池（含已懒创建的 LLM provider 池）的计数快照。"""
        # 各池的具体类型不同，但都提供 snapshot()；用 Any 统一取值即可。
        pools: list[Any] = [
            self.worker,
            self.tool,
            self.wsl,
            self.llm_global,
            *self._llm_pools.values(),
        ]
        return [pool.snapshot().as_dict() for pool in pools]
