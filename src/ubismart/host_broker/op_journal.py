"""A2L 本地操作日志：崩溃恢复时区分“没做”和“结果未知”。

Phase 1 只读操作重试是安全的，但仍要求先落 `op_id`。Phase 2 的写/执行
必须在恢复时把未完成的 op 标成 `unknown`，由 A3 决定验证或终止，
**不能盲目重放**。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import weakref
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

OP_STARTED = "started"
OP_FINISHED = "finished"
OP_FAILED = "failed"
OP_CANCELLED = "cancelled"
OP_UNKNOWN = "unknown"

_TERMINAL = frozenset({OP_FINISHED, OP_FAILED, OP_CANCELLED})


def _now() -> str:
    """返回当前 UTC 时间的 ISO 字符串，作为日志时间戳。"""
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class OpRecord:
    """op_journal 中的一条记录：幂等键、类型、状态与时间/结果。

    `status` 取 `started/finished/failed/cancelled/unknown`；恢复时只有
    `started` 会被改写成 `unknown`，终态记录不再变动。
    """

    op_id: str
    kind: str
    status: str
    started_at: str
    finished_at: str = ""
    result: str = ""
    meta: str = ""


def _close_connection(conn: sqlite3.Connection) -> None:
    """`weakref.finalize` 回调：对象回收时尽力关闭连接，绝不在析构抛错。"""
    try:
        conn.close()
    except Exception:  # noqa: BLE001 - 析构阶段不能抛
        pass


class OpJournal:
    """SQLite 单文件日志；A2L 单实例使用，不做跨进程并发写。

    连接常驻：每次 `start`/`finish` 都新建连接 + 重放 PRAGMA，在 Windows
    上单次约 7ms，直接抬高了每一次 A2L 往返。这里复用一个连接（由
    `_lock` 串行化），提交语义仍是每次落盘。
    """

    def __init__(self, path: str | Path, *, recover: bool = True) -> None:
        """打开常驻 SQLite 连接、初始化 schema 并可选恢复未完成操作。"""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = self._connect()
        self._finalizer = weakref.finalize(
            self, _close_connection, self._conn
        )
        self._init_schema()
        if recover:
            self.recover_started()

    def _connect(self) -> sqlite3.Connection:
        """建立常驻连接并设置 WAL/busy_timeout 等并发参数。"""
        # 所有访问都在 self._lock 内，因此允许跨线程复用。
        conn = sqlite3.connect(
            self.path, timeout=10, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _db(self) -> sqlite3.Connection:
        """返回常驻连接；已关闭时抛错，避免对 None 做操作。"""
        conn = self._conn
        if conn is None:
            raise RuntimeError("OpJournal 已关闭")
        return conn

    def close(self) -> None:
        """关闭常驻连接；可重复调用。"""
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.commit()
            except sqlite3.Error:
                pass
            self._finalizer()
            self._conn = None

    def _init_schema(self) -> None:
        """建表与状态索引（幂等）；op_id 作主键天然实现跨重启去重。"""
        with self._lock:
            conn = self._db()
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ops (
                    op_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT '',
                    result TEXT NOT NULL DEFAULT '',
                    meta TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_ops_status ON ops(status)"
            )
            conn.commit()

    @staticmethod
    def _row(row: sqlite3.Row | None) -> OpRecord | None:
        """把 sqlite Row 映射成 `OpRecord`；None 透传。"""
        if row is None:
            return None
        return OpRecord(
            op_id=str(row["op_id"]),
            kind=str(row["kind"]),
            status=str(row["status"]),
            started_at=str(row["started_at"]),
            finished_at=str(row["finished_at"]),
            result=str(row["result"]),
            meta=str(row["meta"]),
        )

    def start(
        self,
        op_id: str,
        kind: str,
        *,
        meta: dict[str, Any] | None = None,
    ) -> bool:
        """记录一次操作开始；同一 op_id 已存在时返回 False（幂等）。"""
        op_id = str(op_id or "").strip()
        if not op_id:
            raise ValueError("op_id 不能为空")
        with self._lock:
            conn = self._db()
            cur = conn.execute(
                """
                INSERT INTO ops(op_id, kind, status, started_at, meta)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(op_id) DO NOTHING
                """,
                (
                    op_id,
                    str(kind or ""),
                    OP_STARTED,
                    _now(),
                    json.dumps(meta or {}, ensure_ascii=False, sort_keys=True),
                ),
            )
            conn.commit()
            return cur.rowcount > 0

    def finish(
        self,
        op_id: str,
        status: str = OP_FINISHED,
        *,
        result: dict[str, Any] | None = None,
    ) -> bool:
        """写入终态；只允许 finished/failed/cancelled/unknown。"""
        if status not in _TERMINAL and status != OP_UNKNOWN:
            raise ValueError(f"非法终态：{status!r}")
        with self._lock:
            conn = self._db()
            cur = conn.execute(
                """
                UPDATE ops
                   SET status = ?, finished_at = ?, result = ?
                 WHERE op_id = ? AND status IN (?, ?)
                """,
                (
                    status,
                    _now(),
                    json.dumps(result or {}, ensure_ascii=False, sort_keys=True),
                    str(op_id or "").strip(),
                    OP_STARTED,
                    OP_UNKNOWN,
                ),
            )
            conn.commit()
            return cur.rowcount > 0

    def get(self, op_id: str) -> OpRecord | None:
        """按 op_id 读取记录；不存在返回 None。"""
        with self._lock:
            row = self._db().execute(
                "SELECT * FROM ops WHERE op_id = ?",
                (str(op_id or "").strip(),),
            ).fetchone()
        return self._row(row)

    def discard(self, op_id: str) -> bool:
        """删除一条尚未执行的 started 记录。

        授权失败、路径越界等错误在写/执行真正发生前就返回；若把它们留在
        日志里，同一 op_id 带 grant 重试会被误判为“结果未知”。只允许删除
        `started`，终态记录永不删除。
        """
        with self._lock:
            conn = self._db()
            cur = conn.execute(
                "DELETE FROM ops WHERE op_id = ? AND status = ?",
                (str(op_id or "").strip(), OP_STARTED),
            )
            conn.commit()
            return cur.rowcount > 0

    def recover_started(self) -> int:
        """进程重启后把遗留的 started 标成 unknown，返回受影响行数。"""
        with self._lock:
            conn = self._db()
            cur = conn.execute(
                """
                UPDATE ops
                   SET status = ?, finished_at = ?
                 WHERE status = ?
                """,
                (OP_UNKNOWN, _now(), OP_STARTED),
            )
            conn.commit()
            return cur.rowcount

    def unknown(self) -> list[OpRecord]:
        """列出所有 `unknown` 记录（恢复后需要人工/A3 复核的 op）。"""
        with self._lock:
            rows = self._db().execute(
                "SELECT * FROM ops WHERE status = ? ORDER BY started_at",
                (OP_UNKNOWN,),
            ).fetchall()
        return [record for row in rows if (record := self._row(row)) is not None]
