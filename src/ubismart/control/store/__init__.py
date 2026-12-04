"""A2 控制面的会话目录存储（Phase B1/B2）。

按聚合根拆成 mixin；`ControlStore` 保持原有的导入路径与组合方式。

设计边界（与 `docs/ARCHITECTURE.md` §13 一致）：

- 本包是**控制面持久层**：只读写 MySQL/SQLite 中的会话目录、审计索引、通知、
  检索与用量/配额；**不执行工具、不读写工作区**。
- 每个方法自管事务：会话方法以 `with Session(...) as session, session.begin():`
  包出一个提交边界；只读查询用 `Session` 不显式 `begin`，由上下文管理器释放。
  **不跨方法持有事务**，异常即整体回滚。
- 并发不变量：SQLite 会静默忽略 `SELECT ... FOR UPDATE`，所以凡是“读-判断-写”
  必须收敛到一条条件 `UPDATE` 或方言 upsert（见 `usage_record._daily_add`、
  `usage_reserve._reserve_atomic`），不能先读后写回。
- 幂等：审计索引以 `record_hash`、用量快照以 `(tenant, record_hash)`、
  通知以 `(tenant, dedupe_key)` 去重，重复调用不会重复记账。
"""

from __future__ import annotations

from .audit import AuditMixin
from .base import (
    BaseMixin,
    QuotaExceeded,
    _future,
    _now,
    _tags_from_text,
    _tags_to_text,
    _today,
)
from .notifications import NotificationsMixin
from .search import SearchMixin
from .sessions import SessionsMixin
from .usage import UsageMixin, _quota_row, _usage_row

__all__ = [
    "ControlStore",
    "QuotaExceeded",
    "_future",
    "_now",
    "_quota_row",
    "_tags_from_text",
    "_tags_to_text",
    "_today",
    "_usage_row",
]


class ControlStore(
    BaseMixin,
    SessionsMixin,
    AuditMixin,
    NotificationsMixin,
    SearchMixin,
    UsageMixin,
):
    """控制面存储：连接、会话、审计、通知、检索与配额。"""
