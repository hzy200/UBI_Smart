"""Permanent account-deletion guard

Revision ID: 0020_data_write_protection
Revises: 0019_share_links
Create Date: 2026-11-07

MySQL 上用触发器永久禁止 `control_users` 的 DELETE。SQLite 仅保留版本号，
因为 SQLite 没有等价的触发器语义，且业务库不会跑在 SQLite。

触发器是纵深防御：应用账号本身也不应拥有 `control_users` 的 DELETE 权限。
两者同时存在时，误删会在数据库层直接失败。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0020_data_write_protection"
down_revision = "0019_share_links"
branch_labels = None
depends_on = None

_TRIGGER = "trg_control_users_no_delete"


def _set_version(value: str) -> None:
    """更新 control_meta 中的 schema_version 标记。"""
    meta = sa.table(
        "control_meta",
        sa.column("key", sa.String(64)),
        sa.column("value", sa.String(255)),
    )
    op.execute(
        meta.update()
        .where(meta.c.key == "schema_version")
        .values(value=value)
    )


def upgrade() -> None:
    """MySQL 上创建 control_users 的 BEFORE DELETE 禁用触发器，版本号置 20。"""
    if op.get_context().as_sql:
        _set_version("20")
        return
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        # 先删后建，保证重复执行时幂等。
        op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER}")
        op.execute(
            f"""
            CREATE TRIGGER {_TRIGGER}
            BEFORE DELETE ON control_users
            FOR EACH ROW
            SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'control_users deletion is permanently prohibited'
            """
        )
    _set_version("20")


def downgrade() -> None:
    """MySQL 上移除禁用触发器，版本号回到 19。"""
    if op.get_context().as_sql:
        _set_version("19")
        return
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER}")
    _set_version("19")
