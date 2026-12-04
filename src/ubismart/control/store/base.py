"""连接、schema 与健康检查。

从 `control/store.py` 拆出的聚合根 mixin；方法体未改动。
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from ubismart.control.schema import (
    CONTROL_SCHEMA_VERSION,
    Base,
    ControlMeta,
)
from ubismart.control.write_guard import install_engine_guard

_LOG = logging.getLogger(__name__)

class QuotaExceeded(RuntimeError):
    """每日额度不足；携带给 API 层的稳定错误信息。"""

    def __init__(self, details: dict[str, Any]) -> None:
        """构造额度超限异常。

        参数 `details` 是结构化原因（`kind`/`limit`/`used`/`day`），供 API 层
        原样回给前端；异常文本固定为“每日额度已用尽”，调用方不应依赖它做判断。
        """
        super().__init__("每日额度已用尽")
        self.details = details

def _now() -> str:
    """返回当前 UTC 时间（秒精度 ISO8601 字符串）；作为所有时间戳的基准格式。"""
    return datetime.now(UTC).isoformat(timespec="seconds")

def _today() -> str:
    """返回当前 UTC 日期（`YYYY-MM-DD`）；与用量表的 `day` 分区键对齐。"""
    return datetime.now(UTC).date().isoformat()

def _future(seconds: int) -> str:
    """返回 `seconds` 秒后的 UTC 时间字符串；用于预留过期时间。

    下限夹到 1 秒，避免 TTL=0 时预留立即被自己的 `purge_expired_reservations`
    判为过期；常量是输入边界，不是业务逻辑。
    """
    return (
        datetime.now(UTC) + timedelta(seconds=max(1, int(seconds)))
    ).isoformat(timespec="seconds")

def _tags_from_text(value: str) -> list[str]:
    """把数据库里的 tags JSON 文本解析成去噪后的标签列表。

    容错优先：非法 JSON / 非列表一律返回空列表（旧行/手改数据不能让读取崩溃）；
    每个标签去掉首尾空白，最多保留 8 个，与 `_tags_to_text` 的写入上限一致。
    """
    try:
        data = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if str(item).strip()][:8]

def _tags_to_text(tags: Any) -> str:
    """把标签列表规整成待写入的 JSON 文本。

    规范化：每项压缩内部空白、截断到 24 字符、去重，最多保留 8 个；
    非列表输入写回 `[]`。保证同一标签集合总是产生稳定文本，便于比较。
    """
    if not isinstance(tags, list):
        return "[]"
    clean: list[str] = []
    for item in tags:
        text = " ".join(str(item or "").split())[:24]
        if text and text not in clean:
            clean.append(text)
    return json.dumps(clean[:8], ensure_ascii=False)


class BaseMixin:
    """`ControlStore` 的连接、schema 与健康检查。

    负责建立 SQLAlchemy `Engine`、设置 SQLite 并发 pragma、首次建表，并在
    建表后安装写入守卫（`install_engine_guard`）。守卫必须在 schema 初始化
    之后安装，否则受控的建表 DDL/DML 会被自己的守卫拦截。
    """

    def __init__(
        self,
        url: str,
        *,
        auto_create: bool = True,
        pool_size: int = 5,
        max_overflow: int = 10,
        pool_recycle: int = 1800,
        pool_timeout: int = 30,
    ) -> None:
        """建立连接池并可选地初始化 schema。

        - `url`：`AGENT_CONTROL_DB_URL`；空串直接抛 `ValueError`（fail closed，
          不留一个连不上又静默可用的实例）。
        - `auto_create`：仅本地/测试用；生产必须为 False，schema 只由 Alembic 迁移。
        - 连接池参数（`pool_size` 等）只对非 SQLite 生效——SQLite 用默认的单线程
          连接语义，传 QueuePool 参数会被拒绝；SQLite 的并发改为 pragma 调优。
        - 副作用：创建 `Engine`、写入 `self.engine`；`auto_create=True` 时建表并
          安装写入守卫。
        """
        text_url = str(url or "").strip()
        if not text_url:
            raise ValueError("control DB URL 为空")
        connect_args: dict[str, Any] = {}
        if text_url.startswith("sqlite"):
            connect_args["check_same_thread"] = False
        kwargs: dict[str, Any] = {
            "future": True,
            "pool_pre_ping": True,
            "connect_args": connect_args,
        }
        if not text_url.startswith("sqlite"):
            # SQLite（开发/测试）不接受这些 QueuePool 参数。
            kwargs.update(
                pool_size=max(1, int(pool_size)),
                max_overflow=max(0, int(max_overflow)),
                pool_recycle=max(0, int(pool_recycle)),
                pool_timeout=max(1, int(pool_timeout)),
                pool_use_lifo=True,
            )
        self.engine: Engine = create_engine(text_url, **kwargs)
        if text_url.startswith("sqlite"):
            self._apply_sqlite_pragmas()
        if auto_create:
            # schema 初始化本身是受控的 DDL/DML，必须在守卫安装前完成。
            self.ensure_schema()
        install_engine_guard(self.engine)

    def _apply_sqlite_pragmas(self) -> None:
        """SQLite 的并发参数；缺了它们多 worker 会直接 `database is locked`。

        - `WAL`：读写不互相阻塞，否则 `control/backup.py` 的
          `PRAGMA wal_checkpoint(FULL)` 是空操作、备份点一致性无从谈起；
        - `busy_timeout`：写冲突时等锁而不是立刻报错；
        - `synchronous=NORMAL`：WAL 下的常规选择（崩溃可能丢最后几笔提交，
          控制面存的是会话目录与用量，可接受；审计另有 JSONL 哈希链兜底）。

        `:memory:` 与临时库会保持自己的 journal mode，`journal_mode=WAL`
        在那里是无害的空操作。
        """
        engine = self.engine

        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_connection, _record):  # noqa: ANN001, ANN202
            """在每次新建连接时执行 WAL/超时/同步级别 PRAGMA。"""
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.execute("PRAGMA synchronous=NORMAL")
            finally:
                cursor.close()

    def ensure_schema(self) -> None:
        """首次建表；只创建缺失表，不做列迁移。

        `create_all` 只补建缺失的表，不会给已有表加列；需要列迁移时必须走
        Alembic。末尾写入 `schema_version` 存在性标记，重复调用幂等。
        """
        Base.metadata.create_all(self.engine)
        self._ensure_search_fts()
        with Session(self.engine) as session, session.begin():
            if session.get(ControlMeta, "schema_version") is None:
                session.add(
                    ControlMeta(
                        key="schema_version", value=CONTROL_SCHEMA_VERSION
                    )
                )

    def _ensure_search_fts(self) -> None:
        """SQLite 上补建 FTS5 虚表；MySQL/旧 SQLite 回退 LIKE。"""
        if self.engine.dialect.name != "sqlite":
            return
        try:
            with self.engine.begin() as connection:
                connection.execute(
                    text(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS "
                        "control_session_fts USING fts5("
                        "tenant UNINDEXED, thread_id UNINDEXED, title, body, "
                        "tokenize='trigram')"
                    )
                )
        except Exception:  # noqa: BLE001 - FTS 不可用不影响搜索功能
            _LOG.warning("FTS5 不可用，跨会话搜索回退 LIKE", exc_info=True)

    def ping(self) -> bool:
        """轻量连通性检查；供健康端点与降级判断使用。"""
        try:
            with self.engine.connect() as session:
                session.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001 - 数据库故障是预期状态
            return False
        else:
            return True

    def close(self) -> None:
        """释放连接池；关闭后该实例不可复用，仅用于进程/测试收尾。"""
        self.engine.dispose()
