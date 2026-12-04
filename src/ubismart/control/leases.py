"""会话级运行租约（RFC-0001，M4）。

A2 在转发 run/resume 前抢占，A2 崩溃后由 TTL 自动失效。
A3 不连接 MySQL，仍保留自己的进程内活跃判断；两层是互补关系。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, or_, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ubismart.control.schema import RunLease

_LOG = logging.getLogger(__name__)


class LeaseHeld(RuntimeError):
    """会话已被其他租约持有。"""


def _now() -> datetime:
    """返回当前 UTC 时间。"""
    return datetime.now(UTC)


def _fmt(value: datetime) -> str:
    """把时间格式化为带微秒的 ISO 字符串。"""
    return value.isoformat(timespec="microseconds")


class RunLeaseStore:
    """跨实例的会话运行租约表 `run_leases` 的读写入口。

    一个 `session_key`（通常是 `user:thread`）同一时刻只允许一个活跃 run。
    A2 在转发 run/resume 前调用 `acquire` 抢占，抢不到就拒绝重复启动；
    A2 崩溃后无需人工介入，过期行会被 TTL 或启动对账回收。
    本层只保证“不重复启动”，不替代 A3 的进程内运行判断。
    """

    def __init__(self, engine: Engine) -> None:
        """保存数据库引擎。"""
        self.engine = engine

    def acquire(
        self,
        session_key: str,
        owner: str,
        *,
        ttl_s: int = 120,
        lease_id: str = "",
    ) -> str:
        """抢占会话租约，返回本次持有的 `lease_id`。

        参数：`session_key` 非空；`owner` 记归属实例/用户便于运维排查；
        `ttl_s` 为租约有效期（最小 1 秒）；`lease_id` 留空则自动生成。
        并发语义：抢占、续期不依赖 `SELECT ... FOR UPDATE`，而是用条件
        UPDATE/INSERT 在单条语句里完成判定与写入；主键冲突按 fail closed
        视为已被其他实例抢占。抢不到时抛 `LeaseHeld`。
        """
        key = str(session_key or "").strip()
        key = str(session_key or "").strip()
        if not key:
            raise ValueError("session_key 不能为空")
        lease = str(lease_id or uuid.uuid4())
        now = _now()
        now_text = _fmt(now)
        expires = _fmt(now + timedelta(seconds=max(1, int(ttl_s))))
        # 不用 `SELECT ... FOR UPDATE`：SQLite 会**静默忽略**行锁，读-改-写在
        # 两个后端上都不是原子的（两个实例能同时读到"没人持有"再同时写入）。
        # 判定与写入必须落在同一条语句里。
        steal = (
            update(RunLease)
            .where(
                RunLease.session_key == key,
                or_(
                    RunLease.expires_at <= now_text,
                    RunLease.lease_id == lease,
                ),
            )
            .values(
                lease_id=lease,
                owner=str(owner or ""),
                expires_at=expires,
            )
        )
        try:
            with Session(self.engine) as session, session.begin():
                if session.execute(steal).rowcount:
                    return lease
                # 没抢到：要么正被别人持有，要么这一行还不存在。
                row = session.get(RunLease, key)
                if row is not None:
                    raise LeaseHeld(
                        f"会话 {key} 已被租约 {row.lease_id} 持有，"
                        f"到期 {row.expires_at}"
                    )
                session.add(
                    RunLease(
                        session_key=key,
                        lease_id=lease,
                        owner=str(owner or ""),
                        expires_at=expires,
                        created_at=now_text,
                    )
                )
        except IntegrityError as exc:
            # 并发插入撞主键：fail closed —— 当作刚被别的实例抢占。
            raise LeaseHeld(f"会话 {key} 刚被其他实例抢占") from exc
        return lease

    def renew(self, session_key: str, lease_id: str, *, ttl_s: int = 120) -> bool:
        """续期；返回 False 表示租约已不属于自己（被抢占或已释放）。"""
        now = _now()
        statement = (
            update(RunLease)
            .where(
                RunLease.session_key == str(session_key),
                RunLease.lease_id == str(lease_id),
            )
            .values(
                expires_at=_fmt(
                    now + timedelta(seconds=max(1, int(ttl_s)))
                )
            )
        )
        with Session(self.engine) as session, session.begin():
            result = session.execute(statement)
            return bool(result.rowcount)

    def release(self, session_key: str, lease_id: str) -> bool:
        """主动释放自己持有的租约；`lease_id` 不匹配则不删（防误删他人租约）。"""
        statement = delete(RunLease).where(
            RunLease.session_key == str(session_key),
            RunLease.lease_id == str(lease_id),
        )
        with Session(self.engine) as session, session.begin():
            result = session.execute(statement)
            return bool(result.rowcount)

    def force_release(self, session_key: str) -> bool:
        """管理员强制释放整条会话的租约（不校验 lease_id），用于卡死恢复。"""
        statement = delete(RunLease).where(
            RunLease.session_key == str(session_key)
        )
        with Session(self.engine) as session, session.begin():
            result = session.execute(statement)
            return bool(result.rowcount)

    def active(self, session_key: str) -> dict | None:
        """返回未过期的活跃租约；不存在或已过期返回 None。

        只读快照，不做抢占；调用方判断后可再走 `acquire` 的原子路径。
        """
        with Session(self.engine) as session:
            row = session.get(RunLease, str(session_key))
            if row is None:
                return None
            if row.expires_at <= _fmt(_now()):
                return None
            return {
                "session_key": row.session_key,
                "lease_id": row.lease_id,
                "owner": row.owner,
                "expires_at": row.expires_at,
                "created_at": row.created_at,
            }

    def purge_expired(self) -> int:
        """删除所有已过期租约，返回删除行数；启动对账调用。"""
        statement = delete(RunLease).where(
            RunLease.expires_at <= _fmt(_now())
        )
        with Session(self.engine) as session, session.begin():
            result = session.execute(statement)
            return int(result.rowcount or 0)

    def list_active(self, owner: str = "") -> list[dict]:
        """列出未过期租约；可按 `owner` 过滤，用于运维/管理端查看。"""
        with Session(self.engine) as session:
            statement = select(RunLease).where(
                RunLease.expires_at > _fmt(_now())
            )
            if owner:
                statement = statement.where(RunLease.owner == owner)
            return [
                {
                    "session_key": row.session_key,
                    "lease_id": row.lease_id,
                    "owner": row.owner,
                    "expires_at": row.expires_at,
                }
                for row in session.scalars(statement).all()
            ]


class LeaseHeartbeat:
    """独立续租心跳：不依赖 SSE 事件，长静默工具也不会让租约过期。

    `stop_now()` 是同步的，供流结束回调使用；`stop()` 会等待任务退出。
    续租返回 False 说明租约已被其他实例抢走，只记录并停止；真正的
    双写防护仍由 A3 的进程内运行判断与工作区锁承担。
    """

    def __init__(
        self,
        store: RunLeaseStore,
        session_key: str,
        lease_id: str,
        *,
        ttl_s: int = 120,
        interval_s: float | None = None,
    ) -> None:
        """保存租约续期参数并换算合理的续期间隔。"""
        self.store = store
        self.session_key = session_key
        self.lease_id = lease_id
        self.ttl_s = max(1, int(ttl_s))
        self.interval_s = float(
            interval_s
            if interval_s is not None
            else max(1.0, self.ttl_s / 3)
        )
        self._task: asyncio.Task | None = None
        self.lost = False

    async def _run(self) -> None:
        """周期性续租；租约被抢占时记录并停止。"""
        while True:
            await asyncio.sleep(self.interval_s)
            try:
                renewed = await asyncio.to_thread(
                    self.store.renew,
                    self.session_key,
                    self.lease_id,
                    ttl_s=self.ttl_s,
                )
            except Exception:  # noqa: BLE001 - 续租失败交给 TTL
                _LOG.warning("租约续期异常", exc_info=True)
                continue
            if not renewed:
                self.lost = True
                _LOG.warning(
                    "租约已被抢占：session=%s lease=%s",
                    self.session_key,
                    self.lease_id,
                )
                return

    async def start(self) -> None:
        """启动后台续租任务；重复调用不创建多个任务。"""
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    def stop_now(self) -> None:
        """同步取消后台续租任务，不等待其退出。"""
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()

    async def stop(self) -> None:
        """取消并等待后台续租任务退出。"""
        task = self._task
        self.stop_now()
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass
