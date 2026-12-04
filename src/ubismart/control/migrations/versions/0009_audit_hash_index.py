"""audit index lookup by tenant and record hash

Revision ID: 0009_audit_hash_index
Revises: 0008_session_unread_preview
Create Date: 2026-10-27

在 `control_audit_index` 上补 `(tenant, record_hash)` 索引：审计按记录哈希
跨会话去重/定位时需要，而此前的 `(tenant, thread_id, ts)` 前缀帮不上忙。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_audit_hash_index"
down_revision = "0008_session_unread_preview"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """新增 (tenant, record_hash) 索引，版本号置 9。"""
    op.create_index(
        "ix_control_audit_tenant_hash",
        "control_audit_index",
        ["tenant", "record_hash"],
    )
    meta = sa.table(
        "control_meta",
        sa.column("key", sa.String(64)),
        sa.column("value", sa.String(255)),
    )
    op.execute(
        meta.update()
        .where(meta.c.key == "schema_version")
        .values(value="9")
    )


def downgrade() -> None:
    """删除该哈希索引，版本号回到 8。"""
    op.drop_index(
        "ix_control_audit_tenant_hash",
        table_name="control_audit_index",
    )
    meta = sa.table(
        "control_meta",
        sa.column("key", sa.String(64)),
        sa.column("value", sa.String(255)),
    )
    op.execute(
        meta.update()
        .where(meta.c.key == "schema_version")
        .values(value="8")
    )
