"""Session owner binding and MySQL transcript storage

Revision ID: 0021_session_owner_and_transcripts
Revises: 0020_data_write_protection
Create Date: 2026-11-07

- `control_sessions.owner`：显式绑定登录账号；历史行从 tenant（用户名）回填。
- `control_session_transcripts`：完整 UI 轨迹入库，MySQL 用 LONGTEXT。
- 会话/工作区/revision/transcript 四张表加 BEFORE DELETE 触发器；
  删除一律走 tombstone / status=deleted。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import LONGTEXT

revision = "0021_session_transcripts"
down_revision = "0020_data_write_protection"
branch_labels = None
depends_on = None

_TRIGGERS = {
    "control_sessions": "trg_control_sessions_no_delete",
    "workspaces": "trg_workspaces_no_delete",
    "workspace_revisions": "trg_workspace_revisions_no_delete",
    "control_session_transcripts": "trg_control_session_transcripts_no_delete",
}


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


def _has_column(table: str, column: str) -> bool:
    """检查表上是否已存在某列（用于幂等升级）。"""
    inspector = sa.inspect(op.get_bind())
    return column in {item["name"] for item in inspector.get_columns(table)}


def _has_table(table: str) -> bool:
    """检查表是否已存在（用于幂等升级/降级）。"""
    return table in set(sa.inspect(op.get_bind()).get_table_names())


def _create_trigger(table: str, name: str) -> None:
    """为指定表创建 BEFORE DELETE 触发器，以 SQLSTATE 45000 拒绝物理删除。"""
    op.execute(f"DROP TRIGGER IF EXISTS {name}")
    op.execute(
        f"""
        CREATE TRIGGER {name}
        BEFORE DELETE ON {table}
        FOR EACH ROW
        SIGNAL SQLSTATE '45000'
        SET MESSAGE_TEXT = '{table} deletion is permanently prohibited'
        """
    )


def upgrade() -> None:
    """补 owner 列与索引、回填历史行、建轨迹表与删除触发器，版本号置 21。"""
    if op.get_context().as_sql:
        _set_version("21")
        return
    bind = op.get_bind()
    if not _has_column("control_sessions", "owner"):
        op.add_column(
            "control_sessions",
            sa.Column(
                "owner", sa.String(128), nullable=False, server_default=""
            ),
        )
    inspector = sa.inspect(bind)
    indexes = {
        item["name"]
        for item in inspector.get_indexes("control_sessions")
    }
    if "ix_control_sessions_owner" not in indexes:
        op.create_index(
            "ix_control_sessions_owner", "control_sessions", ["owner"]
        )
    # 历史行 tenant 即用户名，回填 owner；已是新值的不动，保证幂等。
    op.execute(
        "UPDATE control_sessions SET owner = tenant "
        "WHERE owner IS NULL OR owner = ''"
    )

    if not _has_table("control_session_transcripts"):
        op.create_table(
            "control_session_transcripts",
            sa.Column("tenant", sa.String(128), primary_key=True),
            sa.Column("thread_id", sa.String(64), primary_key=True),
            sa.Column(
                "owner", sa.String(128), nullable=False, server_default=""
            ),
            # 完整 UI 轨迹（含工具卡片）可能很长，MySQL 用 LONGTEXT，
            # 其他方言回退到普通 TEXT。
            sa.Column(
                "messages",
                sa.Text().with_variant(LONGTEXT, "mysql"),
                nullable=False,
            ),
            sa.Column(
                "created_at", sa.String(32), nullable=False, server_default=""
            ),
            sa.Column(
                "updated_at", sa.String(32), nullable=False, server_default=""
            ),
        )
        op.create_index(
            "ix_control_session_transcripts_owner",
            "control_session_transcripts",
            ["owner"],
        )

    if bind.dialect.name == "mysql":
        for table, name in _TRIGGERS.items():
            _create_trigger(table, name)
    _set_version("21")


def downgrade() -> None:
    """先删触发器，再移除轨迹表与 owner 列/索引，版本号回到 20。"""
    if op.get_context().as_sql:
        _set_version("20")
        return
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        for name in _TRIGGERS.values():
            op.execute(f"DROP TRIGGER IF EXISTS {name}")
    if _has_table("control_session_transcripts"):
        op.drop_index(
            "ix_control_session_transcripts_owner",
            table_name="control_session_transcripts",
        )
        op.drop_table("control_session_transcripts")
    if _has_column("control_sessions", "owner"):
        inspector = sa.inspect(bind)
        indexes = {
            item["name"]
            for item in inspector.get_indexes("control_sessions")
        }
        if "ix_control_sessions_owner" in indexes:
            op.drop_index(
                "ix_control_sessions_owner", table_name="control_sessions"
            )
        op.drop_column("control_sessions", "owner")
    _set_version("20")
