"""控制面写入确认守卫。

所有控制面数据库写入都必须落在一个 `WriteConfirmation` 上下文里：

- HTTP 请求由 `ControlWriteConfirmationMiddleware` 建立；
- 用户主动的 CLI 命令建立 `source="cli"`；
- 由某个请求触发的后台任务通过 contextvars 继承；
- 安全 token 的过期回收使用 `system_gc`，只允许 token 表。

没有上下文的 DML/DDL 在 `enforce` 模式下抛 `WriteNotConfirmed`；
`audit` 模式只记录日志，用于上线前收集遗漏。
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine

_LOG = logging.getLogger(__name__)

_WRITE_KEYWORDS = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "MERGE",
    "CREATE",
    "ALTER",
    "DROP",
    "TRUNCATE",
    "RENAME",
    "GRANT",
    "REVOKE",
}
_TABLE_RE = re.compile(
    r"(?:INSERT\s+INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM|FROM)\s+"
    r"[`\"\[]?([A-Za-z0-9_]+)",
    re.IGNORECASE,
)


class WriteNotConfirmed(RuntimeError):
    """没有人工确认上下文，拒绝写入控制面。"""


@dataclass(frozen=True)
class WriteConfirmation:
    actor: str
    action: str
    source: str
    tenant: str = ""
    action_id: str = ""
    allowed_tables: frozenset[str] = field(default_factory=frozenset)

    def allows(self, table: str) -> bool:
        if not self.allowed_tables:
            return True
        return str(table or "").lower() in self.allowed_tables


_CONFIRMATION: contextvars.ContextVar[WriteConfirmation | None] = (
    contextvars.ContextVar("control_write_confirmation", default=None)
)
_BYPASS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "control_write_guard_bypass", default=False
)


def guard_mode() -> str:
    mode = os.environ.get(
        "AGENT_CONTROL_WRITE_GUARD", "enforce"
    ).strip().lower()
    return mode if mode in {"off", "audit", "enforce"} else "enforce"


def current_confirmation() -> WriteConfirmation | None:
    return _CONFIRMATION.get()


@contextlib.contextmanager
def confirmed_writes(
    *,
    actor: str,
    action: str,
    source: str,
    tenant: str = "",
    action_id: str = "",
    allowed_tables: set[str] | frozenset[str] | None = None,
) -> Iterator[WriteConfirmation]:
    confirmation = WriteConfirmation(
        actor=str(actor or ""),
        action=str(action or ""),
        source=str(source or ""),
        tenant=str(tenant or ""),
        action_id=str(action_id or ""),
        allowed_tables=frozenset(
            str(item).lower() for item in (allowed_tables or ())
        ),
    )
    token = _CONFIRMATION.set(confirmation)
    try:
        yield confirmation
    finally:
        _CONFIRMATION.reset(token)


@contextlib.contextmanager
def without_confirmation() -> Iterator[None]:
    """测试/审计用：显式模拟“没有人工确认”的写入。"""
    token = _CONFIRMATION.set(None)
    try:
        yield
    finally:
        _CONFIRMATION.reset(token)


@contextlib.contextmanager
def bypass_write_guard() -> Iterator[None]:
    """只给 schema 初始化/迁移等受控代码使用。"""
    token = _BYPASS.set(True)
    try:
        yield
    finally:
        _BYPASS.reset(token)


def _first_keyword(statement: str) -> str:
    text = str(statement or "").lstrip()
    if not text:
        return ""
    return text.split(None, 1)[0].upper().rstrip(";")


def _is_write(statement: str, context: Any) -> bool:
    compiled = getattr(context, "compiled", None)
    if compiled is not None:
        if getattr(compiled, "isinsert", False):
            return True
        if getattr(compiled, "isupdate", False):
            return True
        if getattr(compiled, "isdelete", False):
            return True
        if getattr(compiled, "isddl", False):
            return True
    return _first_keyword(statement) in _WRITE_KEYWORDS


def _table_of(statement: str, context: Any) -> str:
    compiled = getattr(context, "compiled", None)
    target = getattr(compiled, "statement", None) if compiled else None
    name = getattr(target, "name", "")
    if name:
        return str(name).lower()
    match = _TABLE_RE.search(str(statement or ""))
    return match.group(1).lower() if match else ""


def _before_cursor_execute(
    conn: Any,
    cursor: Any,
    statement: str,
    parameters: Any,
    context: Any,
    executemany: bool,
) -> None:
    if _BYPASS.get() or not _is_write(statement, context):
        return
    confirmation = _CONFIRMATION.get()
    table = _table_of(statement, context)
    if confirmation is not None and confirmation.allows(table):
        return
    mode = guard_mode()
    action = _first_keyword(statement)
    detail = (
        f"未确认的控制面写入 action={action} table={table or '?'} "
        f"source={getattr(confirmation, 'source', '') if confirmation else 'none'}"
    )
    if mode == "off":
        return
    if mode == "audit":
        _LOG.warning("%s（audit 模式，仅记录）", detail)
        return
    raise WriteNotConfirmed(detail)


def install_engine_guard(engine: Engine) -> None:
    """在控制面 engine 上安装写入守卫；重复调用是幂等的。"""
    if getattr(engine, "_control_write_guard_installed", False):
        return
    engine._control_write_guard_installed = True  # type: ignore[attr-defined]
    event.listen(engine, "before_cursor_execute", _before_cursor_execute)
