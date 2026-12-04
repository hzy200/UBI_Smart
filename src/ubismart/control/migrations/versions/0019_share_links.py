"""Read-only session share links

Revision ID: 0019_share_links
Revises: 0018_api_tokens_webhooks
Create Date: 2026-10-29

Additive only. Payload is the already-redacted snapshot; the URL token is
stored as sha256 only.

新增 `control_share_links`：只读分享链接，保存已脱敏的快照 payload、
token 哈希、过期/撤销时间与浏览次数。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019_share_links"
down_revision = "0018_api_tokens_webhooks"
branch_labels = None
depends_on = None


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
    """按现状创建分享链接表（离线只回写版本号），版本号置 19。"""
    if op.get_context().as_sql:
        _set_version("19")
        return
    inspector = sa.inspect(op.get_bind())
    if "control_share_links" not in set(inspector.get_table_names()):
        op.create_table(
            "control_share_links",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "token_hash",
                sa.String(64),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "tenant", sa.String(128), nullable=False, server_default=""
            ),
            sa.Column(
                "thread_id", sa.String(64), nullable=False, server_default=""
            ),
            sa.Column(
                "created_by",
                sa.String(64),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "title", sa.String(160), nullable=False, server_default=""
            ),
            # payload 是脱敏后的只读快照，不随会话后续变化。
            sa.Column("payload", sa.Text(), nullable=False),
            sa.Column(
                "created_at",
                sa.String(32),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "expires_at",
                sa.String(32),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "revoked_at",
                sa.String(32),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "views",
                sa.Integer(),
                nullable=False,
                server_default="0",
            ),
            # token 哈希唯一；URL 中的明文 token 从不入库。
            sa.UniqueConstraint(
                "token_hash", name="uq_share_token_hash"
            ),
        )
        op.create_index(
            "ix_control_share_links_tenant",
            "control_share_links",
            ["tenant"],
        )
        op.create_index(
            "ix_control_share_links_tenant_thread",
            "control_share_links",
            ["tenant", "thread_id"],
        )
        op.create_index(
            "ix_control_share_links_expires",
            "control_share_links",
            ["expires_at"],
        )
    _set_version("19")


def downgrade() -> None:
    """删除分享链接表，版本号回到 18。"""
    op.drop_table("control_share_links")
    _set_version("18")
