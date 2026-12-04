"""租约/幂等故障注入与启动对账。

覆盖两类生产故障：
- 幂等键在 `begin` 后进程崩溃，行停在 running；
- 租约续期遇到数据库抖动或租约被抢占。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from ubismart.control.idempotency import IdempotencyInFlight, IdempotencyStore
from ubismart.control.leases import LeaseHeartbeat
from ubismart.control.reconcile import reconcile_runtime_state
from ubismart.control.schema import IdempotencyKey
from ubismart.control.store import ControlStore


def _store(tmp_path) -> ControlStore:
    """构造自动建表的临时 SQLite ControlStore。"""
    return ControlStore(f"sqlite:///{tmp_path / 'control.db'}", auto_create=True)


def _insert_key(
    store: ControlStore, key: str, *, expires_in_s: float
) -> None:
    """插入一条指定过期时间的幂等键记录。"""
    now = datetime.now(UTC)
    with Session(store.engine) as session, session.begin():
        session.add(
            IdempotencyKey(
                key=key,
                scope="test",
                status="running",
                response="",
                expires_at=(
                    now + timedelta(seconds=expires_in_s)
                ).isoformat(timespec="microseconds"),
                created_at=(now - timedelta(seconds=30)).isoformat(
                    timespec="microseconds"
                ),
            )
        )


def test_reconcile_clears_expired_running_and_reports_active(tmp_path) -> None:
    """对账清理崩溃遗留的过期 running 幂等键，活跃的仍需挡住重复请求。"""
    store = _store(tmp_path)
    _insert_key(store, "expired", expires_in_s=-5)
    _insert_key(store, "active", expires_in_s=300)
    idem = IdempotencyStore(store.engine)

    result = reconcile_runtime_state(store)

    assert result["idempotency_expired"] == 1
    assert result["idempotency_running"] == 1
    # 过期行删除后，同一个 key 可以重新执行；活跃行仍挡住重复请求。
    assert idem.begin("expired", "test") is None
    with pytest.raises(IdempotencyInFlight):
        idem.begin("active", "test")


def test_lease_heartbeat_survives_transient_renew_errors() -> None:
    """续租遇到数据库抖动时应重试恢复，而不是判定租约丢失。"""
    calls: list[int] = []

    class _FlakyStore:
        """前两次续租抛数据库抖动、第三次成功的租约桩。"""

        def renew(self, *_args, **_kwargs) -> bool:
            """记录调用次数；前两次抛 OSError，之后返回成功。"""
            calls.append(1)
            if len(calls) < 3:
                raise OSError("database is locked")
            return True

    async def run() -> None:
        """启动心跳并等到三次续租后停止，确认未误判租约丢失。"""
        heartbeat = LeaseHeartbeat(
            _FlakyStore(), "session", "lease", ttl_s=1, interval_s=0.01
        )
        await heartbeat.start()
        # 线程池调度在并行负载下可能很慢，不能按固定墙钟断言次数。
        for _ in range(500):
            if len(calls) >= 3:
                break
            await asyncio.sleep(0.01)
        await heartbeat.stop()
        assert heartbeat.lost is False

    asyncio.run(run())
    assert len(calls) >= 3


def test_lease_heartbeat_marks_lost_when_the_lease_is_taken() -> None:
    """`renew` 返回 False（租约被抢占）时应标记 lost，提示运行该让位。"""
    class _StolenStore:
        """始终返回 False 的租约桩，模拟租约被抢占。"""

        def renew(self, *_args, **_kwargs) -> bool:
            """模拟租约已被其他运行抢占。"""
            return False

    async def run() -> bool:
        """启动心跳直到标记 lost 后停止，返回最终状态。"""
        heartbeat = LeaseHeartbeat(
            _StolenStore(), "session", "lease", ttl_s=1, interval_s=0.01
        )
        await heartbeat.start()
        for _ in range(100):
            if heartbeat.lost:
                break
            await asyncio.sleep(0.01)
        await heartbeat.stop()
        return heartbeat.lost

    assert asyncio.run(run()) is True
