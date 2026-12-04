"""workspace host/sandbox kind and A2L handle

Revision ID: 0005_workspace_kind
Revises: 0004_leases_idempotency
Create Date: 2026-10-25

为 `workspaces` 增加三列以区分执行后端（ADR-0015）：
- `kind`：`sandbox`（服务端 WSL/Linux）或 `host`（客户端 A2L）；
- `a2l_id`：绑定持有该 host 工作区的客户端代理标识；
- `root_handle`：A2 侧持有的不透明句柄，绝不落绝对路径。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_workspace_kind"
down_revision = "0004_leases_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """给 workspaces 增加 kind/a2l_id/root_handle 三列，版本号置 5。"""
    # 默认 sandbox：已有工作区都是服务端执行后端。
    op.add_column(
        "workspaces",
        sa.Column(
            "kind", sa.String(16), nullable=False, server_default="sandbox"
        ),
    )
    op.add_column(
        "workspaces",
        sa.Column(
            "a2l_id", sa.String(64), nullable=False, server_default=""
        ),
    )
    op.add_column(
        "workspaces",
        sa.Column(
            "root_handle", sa.String(128), nullable=False, server_default=""
        ),
    )
    meta = sa.table(
        "control_meta",
        sa.column("key", sa.String(64)),
        sa.column("value", sa.String(255)),
    )
    op.execute(
        meta.update()
        .where(meta.c.key == "schema_version")
        .values(value="5")
    )


def downgrade() -> None:
    """删除后端相关三列，版本号回到 4。"""
    op.drop_column("workspaces", "root_handle")
    op.drop_column("workspaces", "a2l_id")
    op.drop_column("workspaces", "kind")
    meta = sa.table(
        "control_meta",
        sa.column("key", sa.String(64)),
        sa.column("value", sa.String(255)),
    )
    op.execute(
        meta.update()
        .where(meta.c.key == "schema_version")
        .values(value="4")
    )
