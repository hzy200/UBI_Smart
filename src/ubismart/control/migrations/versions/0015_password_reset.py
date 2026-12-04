"""Self-service password reset tokens

Revision ID: 0015_password_reset
Revises: 0014_user_access_limit
Create Date: 2026-10-29

Only additive table. `downgrade` rewinds the marker; unused reset tokens are
short-lived data, but we do not delete the table automatically.

新增 `control_password_resets`：只存一次性重置 token 的 sha256、所属用户、
过期与使用时间；成功消费后立即失效，不保留明文 token。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_password_reset"
down_revision = "0014_user_access_limit"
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
    """按现状创建密码重置表与索引（离线只回写版本号），版本号置 15。"""
    if op.get_context().as_sql:
        _set_version("15")
        return
    inspector = sa.inspect(op.get_bind())
    if "control_password_resets" not in set(inspector.get_table_names()):
        # token_hash 作主键：只存 sha256，明文 token 仅在重置链接中出现一次。
        op.create_table(
            "control_password_resets",
            sa.Column("token_hash", sa.String(64), primary_key=True),
            sa.Column(
                "user_id",
                sa.String(36),
                nullable=False,
                server_default="",
            ),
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
                "used_at",
                sa.String(32),
                nullable=False,
                server_default="",
            ),
        )
        op.create_index(
            "ix_control_password_resets_user",
            "control_password_resets",
            ["user_id"],
        )
        op.create_index(
            "ix_control_password_resets_expires",
            "control_password_resets",
            ["expires_at"],
        )
    _set_version("15")


def downgrade() -> None:
    """只回写版本号到 14；不删表（保留策略事实）。"""
    _set_version("14")
