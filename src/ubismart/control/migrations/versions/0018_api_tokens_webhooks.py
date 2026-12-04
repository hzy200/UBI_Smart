"""Personal access tokens and outbound webhooks

Revision ID: 0018_api_tokens_webhooks
Revises: 0017_push_subscriptions
Create Date: 2026-10-29

Additive only. PATs store sha256 only; webhook secrets must remain
recoverable because they sign outbound payloads.

新增：
- `control_api_tokens`：个人访问令牌，只存 sha256、展示前缀与 scope，
  明文 token 仅在创建时返回一次；
- `control_webhooks`：出站 Webhook，保存 HTTPS URL、事件订阅、HMAC secret
  与最近投递状态。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018_api_tokens_webhooks"
down_revision = "0017_push_subscriptions"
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
    """按现状补建 PAT 与 Webhook 表（离线只回写版本号），版本号置 18。"""
    if op.get_context().as_sql:
        _set_version("18")
        return
    inspector = sa.inspect(op.get_bind())
    names = set(inspector.get_table_names())

    if "control_api_tokens" not in names:
        op.create_table(
            "control_api_tokens",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "tenant", sa.String(128), nullable=False, server_default=""
            ),
            sa.Column(
                "user_id", sa.String(36), nullable=False, server_default=""
            ),
            sa.Column(
                "name", sa.String(64), nullable=False, server_default=""
            ),
            sa.Column(
                "token_hash",
                sa.String(64),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "prefix", sa.String(32), nullable=False, server_default=""
            ),
            sa.Column(
                "scopes",
                sa.String(128),
                nullable=False,
                server_default="read",
            ),
            sa.Column(
                "created_at",
                sa.String(32),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "last_used_at",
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
            # token 哈希全局唯一：同一明文 token 不能对应两个 PAT 记录。
            sa.UniqueConstraint(
                "token_hash", name="uq_api_token_hash"
            ),
        )
        op.create_index(
            "ix_control_api_tokens_tenant",
            "control_api_tokens",
            ["tenant"],
        )
        op.create_index(
            "ix_control_api_tokens_user_id",
            "control_api_tokens",
            ["user_id"],
        )
        op.create_index(
            "ix_control_api_tokens_tenant_active",
            "control_api_tokens",
            ["tenant", "revoked_at"],
        )

    if "control_webhooks" not in names:
        op.create_table(
            "control_webhooks",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "tenant", sa.String(128), nullable=False, server_default=""
            ),
            sa.Column(
                "name", sa.String(64), nullable=False, server_default=""
            ),
            sa.Column(
                "url", sa.String(1024), nullable=False, server_default=""
            ),
            sa.Column(
                "secret", sa.String(128), nullable=False, server_default=""
            ),
            sa.Column(
                "events",
                sa.String(128),
                nullable=False,
                server_default="run_finished",
            ),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
            sa.Column(
                "created_at",
                sa.String(32),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "updated_at",
                sa.String(32),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "last_sent_at",
                sa.String(32),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "last_status",
                sa.Integer(),
                nullable=False,
                server_default="0",
            ),
            sa.Column(
                "last_error",
                sa.String(255),
                nullable=False,
                server_default="",
            ),
        )
        op.create_index(
            "ix_control_webhooks_tenant",
            "control_webhooks",
            ["tenant"],
        )
        op.create_index(
            "ix_control_webhooks_tenant_enabled",
            "control_webhooks",
            ["tenant", "enabled"],
        )
    _set_version("18")


def downgrade() -> None:
    """删除 PAT 与 Webhook 表，版本号回到 17。"""
    op.drop_table("control_webhooks")
    op.drop_table("control_api_tokens")
    _set_version("17")
