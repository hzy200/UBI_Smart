"""run leases and idempotency keys

Revision ID: 0004_leases_idempotency
Revises: 0003_revision_pinned
Create Date: 2026-10-25

为跨 A2/A3 的运行协调新增两张表：
- `run_leases`：按 `session_key` 占用的短期租约，带属主与过期时间，
  保证同一会话同一时刻只有一个运行者；
- `idempotency_keys`：短期幂等键，缓存首次请求的响应，避免重复提交
  产生两次副作用。两者都靠 `expires_at` 自然过期，不长期驻留。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_leases_idempotency"
down_revision = "0003_revision_pinned"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """创建 run_leases 与 idempotency_keys 表，版本号置 4。"""
    # session_key 作主键：天然对同一会话的租约做互斥。
    op.create_table(
        "run_leases",
        sa.Column("session_key", sa.String(192), primary_key=True),
        sa.Column(
            "lease_id", sa.String(36), nullable=False, server_default=""
        ),
        sa.Column(
            "owner", sa.String(128), nullable=False, server_default=""
        ),
        sa.Column(
            "expires_at", sa.String(32), nullable=False, server_default=""
        ),
        sa.Column(
            "created_at", sa.String(32), nullable=False, server_default=""
        ),
    )
    # key 作主键；response 存首次响应正文，供重复请求直接回放。
    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.String(128), primary_key=True),
        sa.Column(
            "scope", sa.String(32), nullable=False, server_default=""
        ),
        sa.Column(
            "status", sa.String(16), nullable=False, server_default="running"
        ),
        sa.Column("response", sa.Text(), nullable=False),
        sa.Column(
            "expires_at", sa.String(32), nullable=False, server_default=""
        ),
        sa.Column(
            "created_at", sa.String(32), nullable=False, server_default=""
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
        .values(value="4")
    )


def downgrade() -> None:
    """删除两张协调表，版本号回到 3。"""
    op.drop_table("idempotency_keys")
    op.drop_table("run_leases")
    meta = sa.table(
        "control_meta",
        sa.column("key", sa.String(64)),
        sa.column("value", sa.String(255)),
    )
    op.execute(
        meta.update()
        .where(meta.c.key == "schema_version")
        .values(value="3")
    )
