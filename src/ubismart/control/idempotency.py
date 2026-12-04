"""短期幂等键（RFC-0001，M4）。

只用于 A2 的 JSON 写操作（工作区创建/导入/上传/回滚）。
SSE 运行使用租约防止重复启动，不在这里重放事件流。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ubismart.control.schema import IdempotencyKey


class IdempotencyInFlight(RuntimeError):
    """同一个 key 已有请求在执行。"""


def _now() -> datetime:
    """返回当前 UTC 时间。"""
    return datetime.now(UTC)


def _fmt(value: datetime) -> str:
    """把时间格式化为带微秒的 ISO 字符串。"""
    return value.isoformat(timespec="microseconds")


def normalize_key(key: str) -> str:
    """规范化幂等键：去空白，空串表示不启用幂等，超长直接拒绝（防滥用）。"""
    text = str(key or "").strip()
    if not text:
        return ""
    if len(text) > 128:
        raise ValueError("Idempotency-Key 过长（最多 128）")
    return text


class IdempotencyStore:
    """`idempotency_keys` 表的读写：用短期记录保证 JSON 写请求只生效一次。

    状态机为 `running → done`：`begin` 抢占并登记执行，成功回写响应走
    `finish`，异常回滚走 `abort`。过期行由 TTL / 启动对账回收。
    只在 A2 内部使用，不重放 SSE 事件流（那是租约的职责）。
    """

    def __init__(self, engine: Engine) -> None:
        """保存数据库引擎。"""
        self.engine = engine

    def begin(
        self, key: str, scope: str, *, ttl_s: int = 600
    ) -> dict | None:
        """返回已完成的响应；None 表示本次请求需要执行。

        若同一 key 已 `done`，直接返回缓存的 JSON；若仍 `running` 则抛
        `IdempotencyInFlight`（客户端应视为 409）。`scope` 仅作操作分类
        标记，不参与唯一性判定。
        """
        text = normalize_key(key)
        if not text:
            return None
        now = _now()
        now_text = _fmt(now)
        expires = _fmt(now + timedelta(seconds=max(1, int(ttl_s))))
        # 同 `control/leases.py`：`SELECT ... FOR UPDATE` 在 SQLite 上是空操作，
        # 读-改-写不是原子的。抢占改成"条件 UPDATE"，判定与写入一条语句完成。
        claim = (
            update(IdempotencyKey)
            .where(
                IdempotencyKey.key == text,
                IdempotencyKey.expires_at <= now_text,
            )
            .values(
                scope=str(scope or ""),
                status="running",
                response="",
                expires_at=expires,
            )
        )
        try:
            with Session(self.engine) as session, session.begin():
                if session.execute(claim).rowcount:
                    return None
                row = session.get(IdempotencyKey, text)
                if row is None:
                    session.add(
                        IdempotencyKey(
                            key=text,
                            scope=str(scope or ""),
                            status="running",
                            response="",
                            expires_at=expires,
                            created_at=now_text,
                        )
                    )
                    return None
                if row.status == "done":
                    try:
                        payload = json.loads(row.response or "{}")
                    except ValueError:
                        payload = {}
                    return payload if isinstance(payload, dict) else {}
                raise IdempotencyInFlight(
                    f"幂等键 {text} 已有请求在执行"
                )
        except IntegrityError as exc:
            # 并发插入撞主键：fail closed —— 当作已有请求在执行。
            raise IdempotencyInFlight(
                f"幂等键 {text} 已有请求在执行"
            ) from exc

    def finish(
        self, key: str, response: dict, *, ttl_s: int = 600
    ) -> None:
        """把成功响应标为 `done`，供同一 key 的重试直接回放。

        TTL 从完成时刻重新计算，避免慢请求还没回写就过期。
        """
        text = normalize_key(key)
        if not text:
            return
        now = _now()
        with Session(self.engine) as session, session.begin():
            row = session.get(IdempotencyKey, text)
            if row is None:
                session.add(
                    IdempotencyKey(
                        key=text,
                        scope="",
                        status="done",
                        response=json.dumps(
                            response, ensure_ascii=False
                        ),
                        expires_at=_fmt(
                            now + timedelta(seconds=max(1, int(ttl_s)))
                        ),
                        created_at=_fmt(now),
                    )
                )
                return
            row.status = "done"
            row.response = json.dumps(response, ensure_ascii=False)
            row.expires_at = _fmt(
                now + timedelta(seconds=max(1, int(ttl_s)))
            )

    def abort(self, key: str) -> None:
        """执行失败时删除 `running` 行；只删 running，不碰已 `done` 的回放缓存。"""
        text = normalize_key(key)
        if not text:
            return
        with Session(self.engine) as session, session.begin():
            row = session.get(IdempotencyKey, text)
            if row is not None and row.status == "running":
                session.delete(row)

    def purge_expired(self) -> int:
        """删除已过期的幂等行（含 done 缓存），返回行数，控制表增长。"""
        statement = delete(IdempotencyKey).where(
            IdempotencyKey.expires_at <= _fmt(_now())
        )
        with Session(self.engine) as session, session.begin():
            result = session.execute(statement)
            return int(result.rowcount or 0)

    def count_running(self) -> int:
        """当前仍处于 running 的幂等键数量（可观测指标用）。"""
        statement = (
            select(func.count())
            .select_from(IdempotencyKey)
            .where(IdempotencyKey.status == "running")
        )
        with Session(self.engine) as session:
            return int(session.scalar(statement) or 0)

    def reconcile_stuck(self) -> dict[str, int]:
        """清理已过期的 running 行，并报告仍然活跃的 running 数。

        - 过期的 running：上一个进程在 `begin` 后崩溃的遗留。删除后同一 key
          的重试可以重新执行，而不是一直 409 到 TTL；
        - 未过期的 running：可能属于另一个实例，不能删；只计数并交给
          启动对账输出为可观测指标。
        """
        now_text = _fmt(_now())
        statement = delete(IdempotencyKey).where(
            IdempotencyKey.status == "running",
            IdempotencyKey.expires_at <= now_text,
        )
        with Session(self.engine) as session, session.begin():
            removed = int(session.execute(statement).rowcount or 0)
        return {"removed": removed, "running": self.count_running()}
