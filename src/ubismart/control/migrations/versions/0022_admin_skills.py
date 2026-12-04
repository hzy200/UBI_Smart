"""Admin-managed skill packages

Revision ID: 0022_admin_skills
Revises: 0021_session_transcripts
Create Date: 2026-11-20

- `control_skills`：技能目录与当前激活版本；
- `control_skill_versions`：不可变版本、哈希与四眼审批状态；
- 包字节不进 MySQL，由共享只读卷 `AGENT_SKILLS_REPO` 承载（RFC-0012）。
- MySQL 上用 BEFORE DELETE 触发器禁止物理删除；删除走 tombstone。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import LONGTEXT

revision = "0022_admin_skills"
down_revision = "0021_session_transcripts"
branch_labels = None
depends_on = None

_TRIGGERS = {
    "control_skills": "trg_control_skills_no_delete",
    "control_skill_versions": "trg_control_skill_versions_no_delete",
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
    """按现状创建技能目录/版本表与删除触发器（离线只回写版本号），版本号置 22。"""
    if op.get_context().as_sql:
        _set_version("22")
        return

    if not _has_table("control_skills"):
        op.create_table(
            "control_skills",
            sa.Column("skill_id", sa.String(64), primary_key=True),
            sa.Column("name", sa.String(64), nullable=False),
            sa.Column(
                "description", sa.String(200), nullable=False,
                server_default="",
            ),
            sa.Column(
                "status", sa.String(16), nullable=False,
                server_default="active",
            ),
            sa.Column(
                "current_version", sa.String(32), nullable=False,
                server_default="",
            ),
            sa.Column(
                "scope", sa.String(32), nullable=False,
                server_default="global",
            ),
            sa.Column(
                "created_by", sa.String(128), nullable=False,
                server_default="",
            ),
            sa.Column(
                "created_at", sa.String(32), nullable=False,
                server_default="",
            ),
            sa.Column(
                "updated_at", sa.String(32), nullable=False,
                server_default="",
            ),
            # 技能名全局唯一；同名覆盖内置版本由 current_version 表达。
            sa.UniqueConstraint("name", name="uq_control_skills_name"),
        )
        op.create_index(
            "ix_control_skills_status", "control_skills", ["status"]
        )
        op.create_index(
            "ix_control_skills_scope", "control_skills", ["scope"]
        )

    if not _has_table("control_skill_versions"):
        op.create_table(
            "control_skill_versions",
            # (skill_id, version) 复合主键：同一技能的版本不可变、不可重号。
            sa.Column("skill_id", sa.String(64), primary_key=True),
            sa.Column("version", sa.String(32), primary_key=True),
            sa.Column(
                "sha256", sa.String(64), nullable=False,
                server_default="",
            ),
            sa.Column(
                "size_bytes", sa.Integer, nullable=False,
                server_default="0",
            ),
            sa.Column(
                "unpacked_size", sa.Integer, nullable=False,
                server_default="0",
            ),
            sa.Column(
                "file_count", sa.Integer, nullable=False,
                server_default="0",
            ),
            # manifest 可能较大，MySQL 用 LONGTEXT，其他方言回退普通 TEXT。
            sa.Column(
                "manifest_json",
                sa.Text().with_variant(LONGTEXT(), "mysql"),
                nullable=False,
            ),
            sa.Column(
                "storage_key", sa.String(128), nullable=False,
                server_default="",
            ),
            sa.Column(
                "uploaded_by", sa.String(128), nullable=False,
                server_default="",
            ),
            sa.Column(
                "uploaded_at", sa.String(32), nullable=False,
                server_default="",
            ),
            sa.Column(
                "approval_status", sa.String(16), nullable=False,
                server_default="pending",
            ),
            sa.Column(
                "approved_by", sa.String(128), nullable=False,
                server_default="",
            ),
            sa.Column(
                "approved_at", sa.String(32), nullable=False,
                server_default="",
            ),
            sa.Column(
                "reject_reason", sa.String(500), nullable=False,
                server_default="",
            ),
            sa.Column(
                "state", sa.String(16), nullable=False,
                server_default="inactive",
            ),
            sa.Column(
                "activated_at", sa.String(32), nullable=False,
                server_default="",
            ),
            sa.Column(
                "superseded_at", sa.String(32), nullable=False,
                server_default="",
            ),
        )
        op.create_index(
            "ix_control_skill_versions_sha256",
            "control_skill_versions",
            ["sha256"],
        )
        op.create_index(
            "ix_control_skill_versions_uploaded_by",
            "control_skill_versions",
            ["uploaded_by"],
        )
        op.create_index(
            "ix_control_skill_versions_approval_status",
            "control_skill_versions",
            ["approval_status"],
        )
        op.create_index(
            "ix_control_skill_versions_state",
            "control_skill_versions",
            ["state"],
        )
        op.create_index(
            "ix_control_skill_versions_skill_state",
            "control_skill_versions",
            ["skill_id", "state"],
        )

    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        for table, trigger in _TRIGGERS.items():
            _create_trigger(table, trigger)
    _set_version("22")


def downgrade() -> None:
    """先删触发器，再删版本表与目录表，版本号回到 21。"""
    if op.get_context().as_sql:
        return
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        for trigger in _TRIGGERS.values():
            op.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    if _has_table("control_skill_versions"):
        op.drop_table("control_skill_versions")
    if _has_table("control_skills"):
        op.drop_table("control_skills")
    _set_version("21")
