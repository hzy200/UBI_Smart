"""session pin/archive/tags

Revision ID: 0007_session_meta
Revises: 0006_session_workspace_binding
Create Date: 2026-10-27

给 `control_sessions` 增加会话列表所需的元数据：
- `pinned`：置顶；
- `archived`：归档（仅影响列表展示与默认过滤）；
- `tags`：逗号分隔的短标签串（最多 8 个），用 VARCHAR 而非 TEXT，
  以便在 MySQL 上带默认值。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_session_meta"
down_revision = "0006_session_workspace_binding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """给 control_sessions 增加 pinned/archived/tags 列，版本号置 7。"""
    op.add_column(
        "control_sessions",
        sa.Column("pinned", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "control_sessions",
        sa.Column("archived", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    # MySQL 不允许 TEXT 列带字面量默认值；tags 最多 8 个短标签，用 VARCHAR。
    op.add_column(
        "control_sessions",
        sa.Column("tags", sa.String(1024), nullable=False, server_default=""),
    )
    meta = sa.table(
        "control_meta",
        sa.column("key", sa.String(64)),
        sa.column("value", sa.String(255)),
    )
    op.execute(
        meta.update()
        .where(meta.c.key == "schema_version")
        .values(value="7")
    )


def downgrade() -> None:
    """删除会话元数据三列，版本号回到 6。"""
    op.drop_column("control_sessions", "tags")
    op.drop_column("control_sessions", "archived")
    op.drop_column("control_sessions", "pinned")
    meta = sa.table(
        "control_meta",
        sa.column("key", sa.String(64)),
        sa.column("value", sa.String(255)),
    )
    op.execute(
        meta.update()
        .where(meta.c.key == "schema_version")
        .values(value="6")
    )
