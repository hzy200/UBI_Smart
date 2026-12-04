"""M4：会话级运行租约。"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session

from ubismart.control.leases import LeaseHeartbeat, LeaseHeld, RunLeaseStore
from ubismart.control.schema import Base, RunLease
from ubismart.control.write_guard import confirmed_writes
from ubismart.web.routes.runs import lease_conflict_detail
from ubismart.web.services import AgentGateway, _terminal_marker


@pytest.fixture()
def store(tmp_path) -> RunLeaseStore:
    """构造临时 SQLite 并建表，返回租约存储。"""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'control.db'}", future=True
    )
    Base.metadata.create_all(engine)
    return RunLeaseStore(engine)


def test_acquire_and_release(store: RunLeaseStore) -> None:
    """获取租约后 active 可见，释放后消失。"""
    lease = store.acquire("alice:t1", "a2-1", ttl_s=60)
    assert lease
    assert store.active("alice:t1")["lease_id"] == lease
    assert store.release("alice:t1", lease) is True
    assert store.active("alice:t1") is None


def test_second_acquire_is_rejected(store: RunLeaseStore) -> None:
    """同一会话第二个租约请求抛 LeaseHeld。"""
    store.acquire("alice:t1", "a2-1", ttl_s=60)
    with pytest.raises(LeaseHeld):
        store.acquire("alice:t1", "a2-2", ttl_s=60)


def test_same_lease_id_can_reacquire(store: RunLeaseStore) -> None:
    """相同 lease_id 可重复获取（幂等续用）。"""
    first = store.acquire(
        "alice:t1", "a2-1", ttl_s=60, lease_id="same"
    )
    second = store.acquire(
        "alice:t1", "a2-1", ttl_s=60, lease_id="same"
    )
    assert first == second == "same"


def test_expired_lease_can_be_taken(store: RunLeaseStore) -> None:
    """过期租约不再 active，可被新实例取代。"""
    lease = store.acquire("alice:t1", "a2-1", ttl_s=1)
    engine = store.engine
    past = (
        datetime.now(UTC) - timedelta(seconds=5)
    ).isoformat(timespec="microseconds")
    with Session(engine) as session, session.begin():
        session.execute(
            update(RunLease)
            .where(RunLease.session_key == "alice:t1")
            .values(expires_at=past)
        )
    assert store.active("alice:t1") is None
    replacement = store.acquire("alice:t1", "a2-2", ttl_s=60)
    assert replacement != lease


def test_renew_and_force_release(store: RunLeaseStore) -> None:
    """正确 lease 可续租、错误 lease 拒绝；force_release 无条件释放。"""
    lease = store.acquire("alice:t1", "a2-1", ttl_s=60)
    assert store.renew("alice:t1", lease, ttl_s=120) is True
    assert store.renew("alice:t1", "wrong", ttl_s=120) is False
    assert store.force_release("alice:t1") is True
    assert store.active("alice:t1") is None


def test_purge_expired(store: RunLeaseStore) -> None:
    """清理过期租约返回条数，active 列表随之清空。"""
    store.acquire("alice:t1", "a2-1", ttl_s=1)
    engine = store.engine
    past = (
        datetime.now(UTC) - timedelta(seconds=5)
    ).isoformat(timespec="microseconds")
    with Session(engine) as session, session.begin():
        session.execute(
            update(RunLease).values(expires_at=past)
        )
    assert store.purge_expired() == 1
    assert store.list_active() == []


def test_lease_conflict_detail_points_to_stream() -> None:
    """冲突详情指向流式地址；同 lease 幂等、异 lease 非幂等。"""
    detail = lease_conflict_detail(
        "t1", "k1", {"lease_id": "k1"}
    )
    assert detail["code"] == "run_in_progress"
    assert detail["thread_id"] == "t1"
    assert detail["stream_url"] == "/api/stream/t1"
    assert detail["idempotent"] is True
    other = lease_conflict_detail("t1", "k1", {"lease_id": "other"})
    assert "idempotent" not in other


def test_sqlite_control_store_enables_wal(tmp_path) -> None:
    """没有 WAL / busy_timeout 时，多 worker 并发写会直接 `database is locked`。"""
    from ubismart.control.store import ControlStore

    store = ControlStore(f"sqlite:///{tmp_path / 'control.db'}")
    with store.engine.connect() as conn:
        mode = str(
            conn.exec_driver_sql("PRAGMA journal_mode").scalar()
        ).lower()
        timeout = int(
            conn.exec_driver_sql("PRAGMA busy_timeout").scalar() or 0
        )
    assert mode == "wal"
    assert timeout >= 1000


def test_concurrent_acquire_grants_exactly_one_lease(tmp_path) -> None:
    """SQLite 会**静默忽略**行锁：读-改-写不是原子的话多实例会同时拿到租约。"""
    from ubismart.control.store import ControlStore

    store = ControlStore(f"sqlite:///{tmp_path / 'control.db'}")
    leases = RunLeaseStore(store.engine)
    granted: list[str] = []
    rejected: list[LeaseHeld] = []
    failures: list[BaseException] = []
    barrier = threading.Barrier(4)

    def _worker(index: int) -> None:
        """并发工作者：对齐屏障后抢租约，分别收集成功/被拒/异常。"""
        try:
            with confirmed_writes(
                actor="test", action="concurrency", source="test"
            ):
                barrier.wait(timeout=10)
                granted.append(
                    leases.acquire("alice:t1", f"a2-{index}", ttl_s=60)
                )
        except LeaseHeld as exc:
            rejected.append(exc)
        except BaseException as exc:  # noqa: BLE001 - 线程里要收集意外失败
            failures.append(exc)

    threads = [
        threading.Thread(target=_worker, args=(index,)) for index in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    # 只允许一种结局：一个人拿到、其余全部被拒。任何 OperationalError /
    # IntegrityError 泄漏都说明并发路径还在裸奔。
    assert failures == []
    assert len(granted) == 1
    assert len(rejected) == 3


def test_terminal_marker_detection() -> None:
    """结束/审批/暂停事件视为终止标记，普通 token 不是。"""
    assert _terminal_marker(b'data: {"type": "run_finished"}')
    assert _terminal_marker(b'data: {"type":"approval_requested"}')
    assert _terminal_marker(
        b'data: {"type": "steering_applied", "action": "pause"}'
    )
    assert not _terminal_marker(b'data: {"type": "assistant_token"}')


class _CountingRenew:
    """续租桩：统计 renew 调用次数并可设定返回值。"""

    def __init__(self, result: bool = True) -> None:
        """保存固定返回值并初始化调用计数。"""
        self.result = result
        self.calls = 0

    def renew(self, _key: str, _lease: str, *, ttl_s: int) -> bool:
        """累加调用次数并返回预设结果。"""
        self.calls += 1
        return self.result


def test_lease_heartbeat_renews_independently() -> None:
    """长静默工具期间没有 SSE 事件，heartbeat 仍要续租。"""
    fake = _CountingRenew()

    async def scenario() -> tuple[int, int]:
        """启动心跳、等到至少两次续租后停止，返回运行中与停止后的次数。"""
        heartbeat = LeaseHeartbeat(
            fake, "alice:t1", "lease-1", ttl_s=3, interval_s=0.02
        )
        await heartbeat.start()
        # 固定 sleep 在满载 CI 上可能竞争不过事件循环；轮询到至少两次续租。
        for _ in range(100):
            if fake.calls >= 2:
                break
            await asyncio.sleep(0.01)
        await heartbeat.stop()
        calls = fake.calls
        await asyncio.sleep(0.05)
        return calls, fake.calls

    calls, after_stop = asyncio.run(scenario())
    assert calls >= 2
    assert after_stop == calls


def test_lease_heartbeat_marks_lost() -> None:
    """续租失败时心跳把租约标记为 lost。"""
    fake = _CountingRenew(result=False)

    async def scenario() -> bool:
        """启动心跳并轮询到 lost 或超时，返回最终 lost 状态。"""
        heartbeat = LeaseHeartbeat(
            fake, "alice:t1", "lease-1", ttl_s=3, interval_s=0.01
        )
        await heartbeat.start()
        # 固定 sleep 在满载 CI 上可能竞争不过事件循环；轮询到 lost 或超时。
        for _ in range(100):
            if heartbeat.lost:
                break
            await asyncio.sleep(0.01)
        await heartbeat.stop()
        return heartbeat.lost

    assert asyncio.run(scenario()) is True


def test_proxy_releases_on_stream_end_without_terminal_marker() -> None:
    """客户端断开 / 上游异常时没有 terminal 标记，也必须触发 on_terminal。"""
    fired: list[str] = []

    class _Stream:
        """流式响应桩：返回固定状态码并产出单个 token 事件。"""

        status_code = 200

        async def aiter_bytes(self):  # noqa: ANN202
            """逐块产出非终止的 assistant_token 事件。"""
            yield b'data: {"type": "assistant_token"}\n\n'

    async def scenario() -> None:
        """在无终止标记时走完代理流，验证 on_terminal 仍被触发。"""
        gateway = object.__new__(AgentGateway)
        response = await gateway.proxy(
            _Stream(),
            public_thread="t1",
            on_terminal=lambda: fired.append("terminal"),
        )
        async for _chunk in response.body_iterator:
            pass

    asyncio.run(scenario())
    assert fired == ["terminal"]
