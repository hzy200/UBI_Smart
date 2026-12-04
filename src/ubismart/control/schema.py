"""A2 控制面的数据库 schema（Phase B1）。

设计边界：

- 只放业务/索引数据：会话目录、运行索引、审计索引、Provider 档案、用量汇总、
  企业账号与会话、加密后的上游 provider Key；
- 不放 checkpoint、工作区文件、明文 API Key、Agent 运行时状态；
- 同一套模型跑 MySQL（生产）与 SQLite（开发/测试）；
- 迁移暂由 `create_all` 承担首次建表；生产升级要接 Alembic/迁移脚本，
  不能靠自动建表改已有列。
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Float,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 应用侧 schema 版本号；真正的迁移状态以 alembic_version 为准，两者需同步维护。
CONTROL_SCHEMA_VERSION = "22"


class Base(DeclarativeBase):
    """所有控制面模型的声明基类；共用一份 MetaData 便于 `create_all` 与诊断。"""

    metadata = MetaData()


class ControlMeta(Base):
    """schema 版本/元信息的键值表；`alembic_version` 是迁移的权威标记。"""

    __tablename__ = "control_meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(255), default="")


class ControlSession(Base):
    """会话目录：A2 的业务事实，不替代 A3 的 checkpoint。"""

    __tablename__ = "control_sessions"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 显式绑定到登录账号的用户名；历史行由迁移从 tenant 回填。
    owner: Mapped[str] = mapped_column(String(128), default="", index=True)
    workspace: Mapped[str] = mapped_column(Text, default="")
    # RFC-0001：业务身份用 workspace_id；workspace 是运行时解析结果。
    # 旧行默认空串，由回填脚本幂等补齐。
    workspace_id: Mapped[str] = mapped_column(String(36), default="", index=True)
    # 会话一旦创建就固定绑定；host 会话必须持久化这三个字段，
    # 否则目录丢失/重启后会退回 sandbox 路径，读错工作区。
    workspace_kind: Mapped[str] = mapped_column(String(16), default="")
    a2l_id: Mapped[str] = mapped_column(String(64), default="")
    root_handle: Mapped[str] = mapped_column(String(128), default="")
    access_mode: Mapped[str] = mapped_column(String(16), default="read_only")
    model: Mapped[str] = mapped_column(String(128), default="")
    provider: Mapped[str] = mapped_column(String(128), default="")
    uploaded_bytes: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(String(120), default="")
    # 会话目录展示状态；只影响列表，不影响审计/checkpoint。
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    tags: Mapped[str] = mapped_column(String(1024), default="")
    # 会话列表提示：后台完成/失败时置真，打开会话后清除。
    unread: Mapped[bool] = mapped_column(Boolean, default=False)
    # 最近一条用户/助手消息的纯文本摘要，用于列表预览。
    last_message: Mapped[str] = mapped_column(String(160), default="")
    # tombstone：列表隐藏，但审计/checkpoint 仍由 A3/A4 保留。
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index("ix_control_sessions_tenant_deleted", "tenant", "deleted"),
    )


class ControlSessionTranscript(Base):
    """桌面/Web UI 的完整会话轨迹（含工具卡片）。

    轨迹与 checkpoint 分开：这里只服务列表恢复与导出，不参与模型上下文。
    永久保留，不允许 DELETE；会话删除只写 `control_sessions.deleted`。
    """

    __tablename__ = "control_session_transcripts"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(128), default="", index=True)
    messages: Mapped[str] = mapped_column(
        Text().with_variant(LONGTEXT, "mysql"), default=""
    )
    created_at: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")


class ControlRun(Base):
    """运行索引；状态由 A3 上报，A2 只存查询用副本。"""

    __tablename__ = "control_runs"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(24), default="running")
    started_at: Mapped[str] = mapped_column(String(32), default="")
    finished_at: Mapped[str] = mapped_column(String(32), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)

    __table_args__ = (
        Index("ix_control_runs_tenant_thread", "tenant", "thread_id"),
    )


class ControlAuditIndex(Base):
    """审计查询索引；可信源仍是 A3 的本地哈希链。"""

    __tablename__ = "control_audit_index"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant: Mapped[str] = mapped_column(String(128), default="")
    thread_id: Mapped[str] = mapped_column(String(64), default="")
    ts: Mapped[str] = mapped_column(String(32), default="")
    kind: Mapped[str] = mapped_column(String(32), default="")
    tool: Mapped[str] = mapped_column(String(64), default="")
    level: Mapped[str] = mapped_column(String(16), default="")
    decision: Mapped[str] = mapped_column(String(16), default="")
    ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    record_hash: Mapped[str] = mapped_column(String(64), default="")

    __table_args__ = (
        Index("ix_control_audit_tenant_thread", "tenant", "thread_id", "ts"),
        # 幂等索引按 (tenant, record_hash) 查已有记录；没有这条索引时
        # 每次都要扫描该租户的全部审计行。
        Index("ix_control_audit_tenant_hash", "tenant", "record_hash"),
    )


class ControlProviderProfile(Base):
    """Provider 档案；API Key 不在此表。"""

    __tablename__ = "control_provider_profiles"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    base_url: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    input_cost_per_1m: Mapped[float] = mapped_column(Float, default=0.0)
    output_cost_per_1m: Mapped[float] = mapped_column(Float, default=0.0)
    max_tokens: Mapped[float] = mapped_column(Float, default=0.0)
    max_cost: Mapped[float] = mapped_column(Float, default=0.0)
    capabilities: Mapped[str] = mapped_column(Text, default="[]")
    task_types: Mapped[str] = mapped_column(Text, default="[]")
    updated_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (UniqueConstraint("tenant", "name", name="uq_provider_tenant_name"),)


class ControlUsageDaily(Base):
    """按天/租户/模型的用量汇总；A3 上报，A2 查询。"""

    __tablename__ = "control_usage_daily"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    provider: Mapped[str] = mapped_column(String(128), primary_key=True)
    model: Mapped[str] = mapped_column(String(128), primary_key=True)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)


class RunLease(Base):
    """会话级运行租约（RFC-0001，M4）。

    A2 在转发 run/resume 前抢占；A2 崩溃后由 expires_at 自动失效。
    A3 不连接本表，仍保留进程内活跃判断。
    """

    __tablename__ = "run_leases"

    session_key: Mapped[str] = mapped_column(String(192), primary_key=True)
    lease_id: Mapped[str] = mapped_column(String(36), default="")
    owner: Mapped[str] = mapped_column(String(128), default="")
    expires_at: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")


class IdempotencyKey(Base):
    """短期幂等记录；只存 JSON 响应，不存文件内容。"""

    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    scope: Mapped[str] = mapped_column(String(32), default="")
    # running | done
    status: Mapped[str] = mapped_column(String(16), default="running")
    response: Mapped[str] = mapped_column(Text, default="")
    expires_at: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")


class Workspace(Base):
    """工作区业务身份（RFC-0001）。

    `root_path` 只由 A2 生成，客户端不能提交；文件字节属于 A3/A4。
    本表不存文件内容、checkpoint 或 API Key。
    """

    __tablename__ = "workspaces"

    workspace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant: Mapped[str] = mapped_column(String(128), default="")
    owner: Mapped[str] = mapped_column(String(128), default="")
    slug: Mapped[str] = mapped_column(String(64), default="")
    display_name: Mapped[str] = mapped_column(String(120), default="")
    source: Mapped[str] = mapped_column(String(24), default="upload")
    # host | sandbox：host 的字节在客户端，A2 只存 handle。
    kind: Mapped[str] = mapped_column(String(16), default="sandbox")
    a2l_id: Mapped[str] = mapped_column(String(64), default="")
    root_handle: Mapped[str] = mapped_column(String(128), default="")
    root_path: Mapped[str] = mapped_column(Text, default="")
    # ext4 | mount | ntfs；mount 表示显式降级（性能/隔离更弱）。
    root_kind: Mapped[str] = mapped_column(String(16), default="ext4")
    # provisioning | active | archived | failed | deleted
    status: Mapped[str] = mapped_column(String(16), default="provisioning")
    access_mode: Mapped[str] = mapped_column(String(16), default="read_only")
    quota_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    used_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    degraded_fs: Mapped[bool] = mapped_column(Boolean, default=False)
    # 由旧 control_sessions.workspace 回填而来；不享受新配额/归档语义。
    legacy: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        UniqueConstraint(
            "tenant", "owner", "slug", name="uq_workspace_tenant_owner_slug"
        ),
        Index("ix_workspaces_tenant_status", "tenant", "status"),
        Index("ix_workspaces_owner", "tenant", "owner"),
    )


class WorkspaceRevision(Base):
    """一次导入/上传的不可变快照；归档字节在 A4 的归档盘。"""

    __tablename__ = "workspace_revisions"

    revision_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(36), default="")
    source: Mapped[str] = mapped_column(String(24), default="upload")
    actor: Mapped[str] = mapped_column(String(128), default="")
    git_commit: Mapped[str] = mapped_column(String(64), default="")
    archive_path: Mapped[str] = mapped_column(Text, default="")
    archive_sha256: Mapped[str] = mapped_column(String(64), default="")
    bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    # clean | warn | failed | skipped
    scan_status: Mapped[str] = mapped_column(String(16), default="skipped")
    # active | superseded | pruned
    status: Mapped[str] = mapped_column(String(16), default="active")
    # pinned 不参与自动清理，可独立于状态存在。
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index(
            "ix_workspace_revisions_workspace_created",
            "workspace_id",
            "created_at",
        ),
    )


class ControlWorkspaceAcl(Base):
    """工作区只读共享授权（P1-3）。

    只共享元数据与 revision 的可见性，**不共享执行**：创建会话仍要求
    `workspace.owner == user`，所以被授权者看得到却跑不了。
    """

    __tablename__ = "control_workspace_acl"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant: Mapped[str] = mapped_column(String(128), default="")
    workspace_id: Mapped[str] = mapped_column(String(36), default="")
    grantee: Mapped[str] = mapped_column(String(128), default="")
    # 预留权限位；当前只有 read，写入必须走 owner。
    permission: Mapped[str] = mapped_column(String(16), default="read")
    granted_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        UniqueConstraint(
            "tenant",
            "workspace_id",
            "grantee",
            name="uq_workspace_acl_tenant_ws_grantee",
        ),
        Index(
            "ix_workspace_acl_tenant_grantee", "tenant", "grantee"
        ),
    )


# ---------------------------------------------------------------------------
# 企业账号、会话与配额（迁移 0010）
# ---------------------------------------------------------------------------


class ControlUser(Base):
    """企业成员账号；密码只存 scrypt 哈希。"""

    __tablename__ = "control_users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # 账号作用域；单企业部署默认 default。与租户工作区键解耦。
    tenant: Mapped[str] = mapped_column(String(128), default="default", index=True)
    username: Mapped[str] = mapped_column(String(64))
    email: Mapped[str] = mapped_column(String(255), default="")
    # owner | admin | approver | auditor | member
    role: Mapped[str] = mapped_column(String(16), default="member")
    # 管理员可把成员限制为 read_only / write_ask；会话创建与运行都按此钳制。
    max_access_mode: Mapped[str] = mapped_column(
        String(16), default="write_auto"
    )
    password_hash: Mapped[str] = mapped_column(String(255), default="")
    # active | disabled
    status: Mapped[str] = mapped_column(String(16), default="active")
    created_at: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")
    last_login_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        UniqueConstraint("tenant", "username", name="uq_control_user_tenant_name"),
        Index("ix_control_users_status", "tenant", "status"),
    )


class ControlAuthSession(Base):
    """服务端会话；只存 session token 的 sha256，不存明文。"""

    __tablename__ = "control_auth_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    csrf_secret: Mapped[str] = mapped_column(String(64), default="")
    expires_at: Mapped[str] = mapped_column(String(32), default="")
    revoked_at: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index("ix_control_auth_sessions_expires", "expires_at"),
    )


class ControlPasswordReset(Base):
    """一次性密码重置 token；只存 sha256，成功即标记 used。"""

    __tablename__ = "control_password_resets"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")
    expires_at: Mapped[str] = mapped_column(String(32), default="")
    used_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index("ix_control_password_resets_user", "user_id"),
        Index("ix_control_password_resets_expires", "expires_at"),
    )


class ControlAuthEvent(Base):
    """登录成功/失败/登出/限流事件；不含密码或 token。"""

    __tablename__ = "control_auth_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant: Mapped[str] = mapped_column(String(128), default="", index=True)
    username: Mapped[str] = mapped_column(String(64), default="")
    event: Mapped[str] = mapped_column(String(32), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    request_id: Mapped[str] = mapped_column(String(64), default="")
    ts: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index("ix_control_auth_events_ts", "tenant", "ts"),
        Index(
            "ix_control_auth_events_user_ts", "tenant", "username", "ts"
        ),
    )


class ControlProviderKey(Base):
    """上游模型 Key；只存 AES-GCM 密文与后四位，绝不明文。"""

    __tablename__ = "control_provider_keys"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    user: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64), primary_key=True)
    ciphertext: Mapped[str] = mapped_column(Text, default="")
    nonce: Mapped[str] = mapped_column(String(64), default="")
    key_version: Mapped[int] = mapped_column(Integer, default=1)
    last4: Mapped[str] = mapped_column(String(8), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")


class ControlUserQuota(Base):
    """每日额度；0 表示该维度不限制。"""

    __tablename__ = "control_user_quotas"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    user: Mapped[str] = mapped_column(String(64), primary_key=True)
    daily_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    # 额度以人民币配置；实际用量仍按 USD 记账后再换算。
    daily_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(18, 4), default=0
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_by: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")


class ControlUserUsageDaily(Base):
    """按用户/天的用量与预留；token 含主 agent 与 worker。"""

    __tablename__ = "control_user_usage_daily"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    user: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    worker_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    worker_output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    billed_usd: Mapped[float] = mapped_column(Float, default=0.0)
    runs: Mapped[int] = mapped_column(Integer, default=0)
    reserved_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    reserved_usd: Mapped[float] = mapped_column(Float, default=0.0)

    __table_args__ = (
        Index("ix_control_user_usage_day", "tenant", "day"),
    )


class ControlQuotaReservation(Base):
    """运行期配额预留；带 owner/expires_at，支持多实例与崩溃恢复。"""

    __tablename__ = "control_quota_reservations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant: Mapped[str] = mapped_column(String(128), default="", index=True)
    user: Mapped[str] = mapped_column(String(64), default="", index=True)
    day: Mapped[str] = mapped_column(String(10), default="")
    tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    owner: Mapped[str] = mapped_column(String(64), default="")
    expires_at: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index(
            "ix_control_quota_reservations_user_day",
            "tenant",
            "user",
            "day",
        ),
        Index(
            "ix_control_quota_reservations_expires", "expires_at"
        ),
    )


class ControlUsageEvent(Base):
    """run_end 快照；record_hash 唯一键保证审计重放幂等。"""

    __tablename__ = "control_usage_events"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    record_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user: Mapped[str] = mapped_column(String(64), default="")
    thread_id: Mapped[str] = mapped_column(String(128), default="")
    run_epoch: Mapped[str] = mapped_column(String(36), default="")
    ts: Mapped[str] = mapped_column(String(32), default="")
    tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    worker_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    worker_output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    billed_usd: Mapped[float] = mapped_column(Float, default=0.0)

    __table_args__ = (
        Index("ix_control_usage_events_ts", "tenant", "ts"),
    )


class ControlUsageCursor(Base):
    """同一 thread/run_epoch 的累计值，用于 resume 时取增量。"""

    __tablename__ = "control_usage_cursor"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    # 同一 public thread 可能被不同用户复用；游标必须带 user。
    user: Mapped[str] = mapped_column(String(64), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    run_epoch: Mapped[str] = mapped_column(String(36), default="")
    tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    worker_input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    worker_output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    billed_usd: Mapped[float] = mapped_column(Float, default=0.0)


class ControlUserIdentity(Base):
    """OIDC 身份到本地用户的绑定；同一 issuer+subject 只允许一个用户。"""

    __tablename__ = "control_user_identities"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant: Mapped[str] = mapped_column(String(128), default="default", index=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    issuer: Mapped[str] = mapped_column(String(255), default="")
    subject: Mapped[str] = mapped_column(String(255), default="")
    email: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        UniqueConstraint(
            "tenant",
            "issuer",
            "subject",
            name="uq_user_identity_tenant_issuer_subject",
        ),
    )


class ControlOidcState(Base):
    """一次性 OIDC state/nonce/PKCE verifier；消费后删除。"""

    __tablename__ = "control_oidc_states"

    state: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant: Mapped[str] = mapped_column(String(128), default="default")
    nonce: Mapped[str] = mapped_column(String(128), default="")
    code_verifier: Mapped[str] = mapped_column(String(128), default="")
    redirect_uri: Mapped[str] = mapped_column(String(512), default="")
    # 回调后回跳路径；只接受站内绝对路径。
    return_to: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")
    expires_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index("ix_control_oidc_states_expires", "expires_at"),
    )


class ControlUserMfa(Base):
    """TOTP 密钥密文与恢复码哈希；一个用户一行。"""

    __tablename__ = "control_user_mfa"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    secret_ciphertext: Mapped[str] = mapped_column(Text, default="")
    nonce: Mapped[str] = mapped_column(String(64), default="")
    key_version: Mapped[int] = mapped_column(Integer, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # JSON 数组；只存 sha256(recovery_code)，不存明文。
    recovery_hashes: Mapped[str] = mapped_column(Text, default="[]")
    last_used_step: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")


class ControlMfaChallenge(Base):
    """登录第二步的短时挑战；只存 token 哈希。"""

    __tablename__ = "control_mfa_challenges"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[str] = mapped_column(String(32), default="")
    expires_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index("ix_control_mfa_challenges_expires", "expires_at"),
    )


class ControlApproval(Base):
    """四眼审批事实；L3 决定只能由非发起人的管理员写入。"""

    __tablename__ = "control_approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant: Mapped[str] = mapped_column(String(128), default="default", index=True)
    thread_id: Mapped[str] = mapped_column(String(128), default="")
    call_id: Mapped[str] = mapped_column(String(128), default="")
    tool: Mapped[str] = mapped_column(String(64), default="")
    command: Mapped[str] = mapped_column(Text, default="")
    level: Mapped[str] = mapped_column(String(32), default="")
    level_int: Mapped[int] = mapped_column(Integer, default=0)
    requested_by: Mapped[str] = mapped_column(String(64), default="")
    # pending / approved / denied / expired
    status: Mapped[str] = mapped_column(String(16), default="pending")
    decided_by: Mapped[str] = mapped_column(String(64), default="")
    decided_at: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")
    expires_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        UniqueConstraint(
            "tenant",
            "thread_id",
            "call_id",
            name="uq_approval_tenant_thread_call",
        ),
        Index(
            "ix_control_approvals_pending",
            "tenant",
            "status",
            "created_at",
        ),
    )


class ControlNotification(Base):
    """用户站内通知；跨设备历史以这里为准，前端 localStorage 只做离线缓存。"""

    __tablename__ = "control_notifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # 与审计索引一致：这里的 tenant 是用户名，不是组织。
    tenant: Mapped[str] = mapped_column(String(128), default="", index=True)
    # NULL 表示不去重；审批用 call_id、运行用 thread + run 标识。
    dedupe_key: Mapped[str | None] = mapped_column(
        String(160), nullable=True, default=None
    )
    kind: Mapped[str] = mapped_column(String(24), default="info")
    title: Mapped[str] = mapped_column(String(160), default="")
    body: Mapped[str] = mapped_column(String(500), default="")
    thread_id: Mapped[str] = mapped_column(String(64), default="")
    path: Mapped[str] = mapped_column(String(512), default="")
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        UniqueConstraint(
            "tenant", "dedupe_key", name="uq_notification_tenant_dedupe"
        ),
        Index(
            "ix_control_notifications_tenant_created",
            "tenant",
            "created_at",
        ),
    )


class ControlSessionSearch(Base):
    """跨会话搜索索引（正文由 transcript 保存时写入）。"""

    __tablename__ = "control_session_search"

    tenant: Mapped[str] = mapped_column(String(128), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(160), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index(
            "ix_control_session_search_tenant_updated",
            "tenant",
            "updated_at",
        ),
    )


class ControlPushSubscription(Base):
    """浏览器 Web Push 订阅；endpoint 可能很长，用哈希做唯一键。"""

    __tablename__ = "control_push_subscriptions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # 与通知/审计一致：这里的 tenant 是用户名。
    tenant: Mapped[str] = mapped_column(String(128), default="", index=True)
    endpoint_hash: Mapped[str] = mapped_column(String(64), default="")
    endpoint: Mapped[str] = mapped_column(Text, default="")
    p256dh: Mapped[str] = mapped_column(String(255), default="")
    auth: Mapped[str] = mapped_column(String(128), default="")
    user_agent: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        UniqueConstraint(
            "tenant",
            "endpoint_hash",
            name="uq_push_tenant_endpoint",
        ),
    )


class ControlApiToken(Base):
    """个人访问令牌（PAT）；只存 sha256，明文只在创建时返回一次。"""

    __tablename__ = "control_api_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # 用户名作用域（与通知/审计一致），不是组织 tenant。
    tenant: Mapped[str] = mapped_column(String(128), default="", index=True)
    user_id: Mapped[str] = mapped_column(String(36), default="", index=True)
    name: Mapped[str] = mapped_column(String(64), default="")
    token_hash: Mapped[str] = mapped_column(
        String(64), default="", unique=True, index=True
    )
    # 只用于列表展示，例如 ca_pat_ab12…cd34。
    prefix: Mapped[str] = mapped_column(String(32), default="")
    # 逗号分隔：read,run,audit
    scopes: Mapped[str] = mapped_column(String(128), default="read")
    created_at: Mapped[str] = mapped_column(String(32), default="")
    last_used_at: Mapped[str] = mapped_column(String(32), default="")
    expires_at: Mapped[str] = mapped_column(String(32), default="")
    revoked_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index("ix_control_api_tokens_tenant_active", "tenant", "revoked_at"),
    )


class ControlWebhook(Base):
    """出站 Webhook；secret 用于 HMAC 签名，只在创建时返回一次。"""

    __tablename__ = "control_webhooks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant: Mapped[str] = mapped_column(String(128), default="", index=True)
    name: Mapped[str] = mapped_column(String(64), default="")
    url: Mapped[str] = mapped_column(String(1024), default="")
    # 签名密钥需要可逆保存才能签名；数据库访问本身就是信任边界。
    secret: Mapped[str] = mapped_column(String(128), default="")
    # 逗号分隔：run_finished,run_failed,approval_requested
    events: Mapped[str] = mapped_column(String(128), default="run_finished")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")
    last_sent_at: Mapped[str] = mapped_column(String(32), default="")
    last_status: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(String(255), default="")

    __table_args__ = (
        Index("ix_control_webhooks_tenant_enabled", "tenant", "enabled"),
    )


class ControlShareLink(Base):
    """只读分享链接；存已脱敏快照，token 只存哈希。"""

    __tablename__ = "control_share_links"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    token_hash: Mapped[str] = mapped_column(
        String(64), default="", unique=True, index=True
    )
    tenant: Mapped[str] = mapped_column(String(128), default="", index=True)
    thread_id: Mapped[str] = mapped_column(String(64), default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    title: Mapped[str] = mapped_column(String(160), default="")
    payload: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[str] = mapped_column(String(32), default="")
    expires_at: Mapped[str] = mapped_column(String(32), default="")
    revoked_at: Mapped[str] = mapped_column(String(32), default="")
    views: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (
        Index(
            "ix_control_share_links_tenant_thread",
            "tenant",
            "thread_id",
        ),
        Index("ix_control_share_links_expires", "expires_at"),
    )


class ControlSkill(Base):
    """管理员托管技能：目录级元数据；删除只写 tombstone。"""

    __tablename__ = "control_skills"

    skill_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), default="", unique=True)
    description: Mapped[str] = mapped_column(String(200), default="")
    # active | disabled | deleted
    status: Mapped[str] = mapped_column(
        String(16), default="active", index=True
    )
    current_version: Mapped[str] = mapped_column(String(32), default="")
    # v1 固定 global；预留租户级技能。
    scope: Mapped[str] = mapped_column(
        String(32), default="global", index=True
    )
    created_by: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[str] = mapped_column(String(32), default="")


class ControlSkillVersion(Base):
    """技能包的不可变版本；包字节在共享只读卷，这里只存元数据。"""

    __tablename__ = "control_skill_versions"

    skill_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[str] = mapped_column(String(32), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), default="", index=True)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    unpacked_size: Mapped[int] = mapped_column(Integer, default=0)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    manifest_json: Mapped[str] = mapped_column(
        Text().with_variant(LONGTEXT, "mysql"), default="{}"
    )
    storage_key: Mapped[str] = mapped_column(String(128), default="")
    uploaded_by: Mapped[str] = mapped_column(
        String(128), default="", index=True
    )
    uploaded_at: Mapped[str] = mapped_column(String(32), default="")
    # pending | approved | rejected
    approval_status: Mapped[str] = mapped_column(
        String(16), default="pending", index=True
    )
    approved_by: Mapped[str] = mapped_column(String(128), default="")
    approved_at: Mapped[str] = mapped_column(String(32), default="")
    reject_reason: Mapped[str] = mapped_column(String(500), default="")
    # inactive | active | superseded
    state: Mapped[str] = mapped_column(
        String(16), default="inactive", index=True
    )
    activated_at: Mapped[str] = mapped_column(String(32), default="")
    superseded_at: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index(
            "ix_control_skill_versions_skill_state",
            "skill_id",
            "state",
        ),
    )
