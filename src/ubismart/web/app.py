"""Web 验证界面。

面向公网/多用户的约束：
- 所有 `/api/*`（除公开 `/healthz`）都要求 Bearer Token 或 loopback 匿名；
- runtime 按 `(user, thread)` 隔离，不能跨用户读取/恢复；
- workspace / audit / checkpoint / steering / memory 均按租户隔离；
- 单进程运行：WSL/LLM/worker 配额由进程级 governor 控制；
- 安全头、请求体上限、按用户限流在中间件/依赖层完成。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from dataclasses import replace
from typing import Any

from fastapi import FastAPI, HTTPException

from ubismart.config import Settings, apply_security_profile, get_settings
from ubismart.identity.access import (
    ACCESS_READ_ONLY,
    ACCESS_WRITE_AUTO,
    clamp_access_mode,
    normalize_access_mode,
)
from ubismart.identity.tenancy import TenantError, TenantManager, WebTenant
from ubismart.platform.concurrency import ConcurrencyGovernor
from ubismart.platform.tracing import TracingMiddleware
from ubismart.web.app_errors import install_exception_handlers
from ubismart.web.app_frontend import install_frontend_routes
from ubismart.web.app_routes import RouteContext, register_all_routes
from ubismart.web.assets import resolve_frontend_dirs
from ubismart.web.auth import AuthConfig, AuthUser
from ubismart.web.cors import StrictCORSMiddleware, parse_allowed_origins
from ubismart.web.identity import (
    build_identity_stores as _build_identity_stores,
)
from ubismart.web.local_runtime import LocalRuntimeRegistry, RuntimeEntry
from ubismart.web.middleware import (
    ApiVersionRewriteMiddleware,
    AuditorReadOnlyMiddleware,
    BodySizeLimitMiddleware,
    ControlWriteConfirmationMiddleware,
    FixedWindowRateLimiter,
    FrontendVersionMiddleware,
    HttpMetricsMiddleware,
    RedisFixedWindowRateLimiter,
    RequestIdMiddleware,
    SecurityHeadersMiddleware,
)
from ubismart.web.models import (
    SessionConfig,
)
from ubismart.web.push import PushService
from ubismart.web.routes.admin_skills import SKILL_UPLOAD_PATHS
from ubismart.web.routes.library import (
    LIBRARY_UPLOAD_PATHS,
)
from ubismart.web.services import (
    AgentGateway,
    ProviderService,
    SessionCatalog,
)
from ubismart.web.streaming import StreamManager
from ubismart.web.version import (
    MIN_API_VERSION,
    MIN_FRONTEND_VERSION,
    WEB_API_VERSION,
)

_LOG = logging.getLogger(__name__)


WEB_APPROVAL_MODE = "ask"
# 每个会话的重放缓冲上限；超出后丢最旧事件（序号仍连续）。
_STREAM_BUFFER_MAX_CHARS = 8 * 1024 * 1024
# A2 周期探测 A3；A3 重启后状态自动从 unavailable 回到 ok。
AGENT_PROBE_INTERVAL_S = 5.0


def create_app(
    settings: Settings | None = None,
    auth: AuthConfig | None = None,
    *,
    hsts: bool = False,
    allow_write: bool = False,
    multi_user: bool | None = None,
    default_access_mode: str | None = None,
    stream_buffer: bool = False,
    desktop_mode: bool = False,
    client_source: str = "web",
    event_transport: Any | None = None,
    agent_client: Any | None = None,
) -> FastAPI:
    """装配并返回一个 A2 控制面 FastAPI 应用。

    这是一个“总装函数”：解析配置与安全档 → 构造租户/控制面存储/身份后端 →
    装配 runtime 注册表、Provider/Agent 代理、会话目录 → 安装中间件栈与全部
    路由。拆分部署（A2/A3 分离）时通过注入 `agent_client` 走 HTTP；
    未配置时在同进程内建 runtime。

    参数:
        settings: 覆盖设置；None 时读取环境/`.env`。
        auth: 认证配置；None 时由设置构造。
        hsts: 是否强制 HSTS（HTTPS 部署）。
        allow_write: 服务端是否允许写会话（Web 默认只读）。
        multi_user: 强制多用户模式；None 时按账号配置推断。
        default_access_mode: 缺省会话权限模式。
        stream_buffer: 是否启用缓冲 SSE（后台 task + 重放）。
        desktop_mode: 桌面壳模式（决定前端托管与 consent 桥）。
        client_source: 客户端来源标识（web/desktop 等）。
        event_transport: 共享事件传输实现；None 时按配置构建。
        agent_client: A2→A3 的 HTTP 客户端；None 时同进程建 runtime。
    返回:
        装配完成的 FastAPI 应用。
    """
    settings = apply_security_profile(settings or get_settings())
    cors_origins = parse_allowed_origins(settings.web_cors_allowed_origins)
    if (
        desktop_mode
        and settings.workspace_registry
        and not str(settings.workspace_mount_roots or "").strip()
    ):
        # 桌面默认只允许从 Windows 盘（/mnt）导入；企业必须显式配置根。
        settings = settings.model_copy(
            update={"workspace_mount_roots": "/mnt/"}
        )
    # provider 档案是叠加在环境配置之上的；保留环境基线用于删除档案后回退。
    base_llm_providers = str(settings.llm_providers or "")
    serve_frontend, frontend_dir, static_dir = resolve_frontend_dirs(
        settings, desktop_mode
    )
    auth = auth or AuthConfig.from_settings(settings)
    openapi_enabled = bool(getattr(settings, "web_openapi", False))
    app = FastAPI(
        title="UBISmart",
        docs_url="/docs" if openapi_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if openapi_enabled else None,
    )

    install_exception_handlers(app)

    # 认证开启 ≠ 多用户。桌面壳有 token，但仍是单用户本地模式。
    accounts_expected = bool(
        settings.web_accounts_enabled and str(settings.control_db_url or "").strip()
    )
    is_multi_user = (
        True
        if accounts_expected
        else (auth.enabled if multi_user is None else bool(multi_user))
    )
    default_access = normalize_access_mode(default_access_mode)
    app.state.is_multi_user = is_multi_user

    # 单进程内所有租户共享一套资源池。
    governor = ConcurrencyGovernor(settings)
    tenants = TenantManager(
        settings, governor=governor, multi_user=is_multi_user
    )

    # A2 控制面：仅当配置了数据库时启用；默认仍走 gui-sessions.json。
    # 数据库不可用时进入只读降级，不能让整个控制面起不来。
    control_store = None
    control_db_url = str(settings.control_db_url or "").strip()
    control_db_status: dict[str, Any] = {"state": "disabled"}
    if control_db_url:
        from ubismart.control.store import ControlStore

        try:
            control_store = ControlStore(
                control_db_url,
                auto_create=bool(settings.control_db_auto_create),
            )
            control_db_status = {"state": "ok"}
        except Exception as exc:  # noqa: BLE001 - 降级是契约行为
            control_db_status = {
                "state": "degraded",
                "error": f"{type(exc).__name__}: {exc}",
            }
            _LOG.warning(
                "控制面数据库不可用，进入只读降级：%s", exc
            )

    # 启动对账：清掉上一进程遗留的过期租约/幂等键，并把仍处于 running
    # 的数量写成 gauge。对账失败不阻断启动（数据库问题已在上面降级）。
    app.state.control_reconciliation: dict[str, int] = {}
    if control_store is not None:
        from ubismart.control.reconcile import reconcile_runtime_state
        from ubismart.control.write_guard import confirmed_writes

        try:
            with confirmed_writes(
                actor="startup",
                action="reconcile",
                source="startup",
            ):
                app.state.control_reconciliation = reconcile_runtime_state(
                    control_store
                )
        except Exception as exc:  # noqa: BLE001 - 对账失败不阻断启动
            _LOG.warning("控制面启动对账失败：%s", exc)

    # 管理员托管技能：仅当启用且配置了共享只读卷时可用。
    skill_service = None
    if control_store is not None and settings.skills_enabled:
        repo_root = str(settings.skills_repo or "").strip()
        if not repo_root:
            _LOG.warning(
                "AGENT_SKILLS_ENABLED=true 但 AGENT_SKILLS_REPO 为空；"
                "技能管理不可用"
            )
        else:
            from ubismart.control.skills import SkillService

            try:
                skill_service = SkillService(
                    control_store.engine,
                    repo_root,
                    require_four_eyes=bool(
                        settings.skills_require_four_eyes
                    ),
                    max_package_bytes=int(
                        settings.skills_max_package_bytes
                    ),
                    max_unpacked_bytes=int(
                        settings.skills_max_unpacked_bytes
                    ),
                    max_files=int(settings.skills_max_files),
                    max_file_bytes=int(settings.skills_max_file_bytes),
                )
            except Exception as exc:  # noqa: BLE001 - 不阻断控制面启动
                _LOG.warning("技能仓库初始化失败：%s", exc)
    app.state.skill_service = skill_service

    api_token_store = None
    webhook_store = None
    webhook_service = None
    share_store = None
    if control_store is not None:
        # 保留期清理必须人工确认：启动时不再自动删除过期预留。
        _LOG.info("控制面自动保留期清理已禁用；请通过显式维护操作执行")
        from ubismart.control.shares import ShareStore
        from ubismart.control.webhooks import (
            WebhookService,
            WebhookStore,
        )

        webhook_store = WebhookStore(control_store.engine)
        webhook_service = WebhookService(webhook_store)
        share_store = ShareStore(control_store.engine)

    if settings.web_accounts_enabled:
        if not control_db_url:
            raise RuntimeError(
                "AGENT_WEB_ACCOUNTS_ENABLED=true 时必须配置 "
                "AGENT_CONTROL_DB_URL（生产要求 MySQL）"
            )
        if settings.web_accounts_require_mysql:
            from sqlalchemy.engine import make_url

            backend = make_url(control_db_url).get_backend_name()
            if backend != "mysql":
                raise RuntimeError(
                    "企业账号要求 MySQL（AGENT_CONTROL_DB_URL 当前为 "
                    f"{backend}）；仅本地测试可设置 "
                    "AGENT_WEB_ACCOUNTS_REQUIRE_MYSQL=false"
                )

    # 企业账号：只有显式开启且控制面数据库可用时才绑定会话后端。
    account_store = None
    session_store = None
    auth_events = None
    password_resets = None
    credential_store = None
    if control_store is not None and settings.web_accounts_enabled:
        from ubismart.control.credentials import CredentialStore

        credential_store = CredentialStore.from_settings(
            control_store.engine, settings
        )
    if control_store is not None and settings.web_accounts_enabled:
        from ubismart.control.accounts import (
            AuthEventStore,
            PasswordResetStore,
            SessionStore,
            UserStore,
        )

        account_store = UserStore(
            control_store.engine, tenant=settings.web_account_tenant
        )
        session_store = SessionStore(
            control_store.engine,
            ttl_s=settings.web_session_ttl_s,
            idle_ttl_s=settings.web_session_idle_ttl_s,
        )
        auth_events = AuthEventStore(
            control_store.engine, tenant=settings.web_account_tenant
        )
        password_resets = PasswordResetStore(
            control_store.engine,
            ttl_s=settings.web_password_reset_ttl_s,
        )
        auth.bind_accounts(account_store, session_store)
        if account_store is not None:
            from ubismart.control.api_tokens import ApiTokenStore

            api_token_store = ApiTokenStore(control_store.engine)
            auth.api_tokens = api_token_store
        if settings.control_db_auto_create:
            _LOG.warning(
                "企业账号已启用且 AGENT_CONTROL_DB_AUTO_CREATE=true；"
                "生产环境应关闭自动建表并使用 Alembic 迁移"
            )
    elif settings.web_accounts_enabled:
        _LOG.warning(
            "AGENT_WEB_ACCOUNTS_ENABLED 已开启，但控制面数据库不可用；"
            "账号登录保持关闭"
        )
    app.state.account_store = account_store
    app.state.session_store = session_store

    # RFC-0004：OIDC / MFA / 四眼审批。默认关闭；开启时前置条件不满足
    # 直接失败，避免“配置了却静默不生效”。
    identity = _build_identity_stores(
        settings, control_store, account_store, session_store
    )
    oidc_client = identity.oidc_client
    oidc_states = identity.oidc_states
    mfa_store = identity.mfa_store
    mfa_challenges = identity.mfa_challenges
    approval_store = identity.approval_store
    app.state.oidc_client = oidc_client
    app.state.mfa_store = mfa_store
    app.state.approval_store = approval_store

    def _record_approval(
        user: AuthUser,
        _tenant: Any,
        public_thread: str,
        event: dict[str, Any],
    ) -> None:
        """把审批请求写入四眼审批队列；未启用审批存储时为空操作。"""
        if approval_store is None:
            return
        approval_store.record_pending(
            tenant=user.tenant,
            thread_id=public_thread,
            call_id=str(event.get("request_id") or ""),
            tool=str(event.get("tool") or ""),
            command=str(event.get("command") or ""),
            level=str(event.get("level") or ""),
            level_int=int(event.get("level_int") or 0),
            requested_by=user.name,
            ttl_s=int(settings.approval_ttl_s or 3600),
        )

    # M4：运行租约与幂等键只在控制面数据库可用时装配。
    run_leases = None
    idempotency = None
    app_instance_id = uuid.uuid4().hex[:12]
    if control_store is not None:
        from ubismart.control.idempotency import IdempotencyStore
        from ubismart.control.leases import RunLeaseStore

        run_leases = RunLeaseStore(control_store.engine)
        idempotency = IdempotencyStore(control_store.engine)

    # RFC-0001：注册表只在启用且数据库可用时装配；否则路由返回 404/503。
    workspace_store = None
    if settings.workspace_registry:
        if control_store is None:
            _LOG.warning(
                "工作区注册表已启用，但控制面数据库不可用；注册表不可用"
            )
        else:
            from ubismart.control.workspaces import (
                WorkspacePolicy,
                WorkspaceStore,
            )

            policy = WorkspacePolicy.from_settings(settings)
            if not policy.root:
                try:
                    policy = replace(
                        policy, root=tenants.workspaces_root
                    )
                except Exception as exc:  # noqa: BLE001 - 无 WSL 时降级
                    _LOG.warning("无法解析默认工作区根：%s", exc)
            if policy.root:
                workspace_store = WorkspaceStore(
                    control_store.engine, policy
                )
            else:
                _LOG.warning(
                    "工作区注册表已启用，但 AGENT_WORKSPACE_ROOT 为空"
                )

    def _mark_db_degraded(exc: Exception) -> None:
        """标记控制面 DB 进入只读降级（记录错误类型，便于运维定位）。"""
        app.state.control_db_status = {
            "state": "degraded",
            "error": f"{type(exc).__name__}: {exc}",
        }

    def _control_db_degraded() -> bool:
        """配置了 DB 但当前不可用（未建成或已 degraded）。"""
        return bool(control_db_url) and (
            control_store is None
            or app.state.control_db_status.get("state") == "degraded"
        )

    def _reject_if_db_degraded() -> None:
        """依赖控制面 DB 的写路由在降级时显式 503，避免静默丢写。"""
        if _control_db_degraded():
            raise HTTPException(
                status_code=503,
                detail=(
                    "控制面数据库不可用；当前为只读降级模式，"
                    "请恢复数据库后重启控制面"
                ),
            )

    owns_transport = event_transport is None
    transport = event_transport
    if (
        not stream_buffer
        and transport is None
        and str(settings.event_transport or "memory").strip().lower()
        == "redis"
    ):
        raise ValueError(
            "AGENT_EVENT_TRANSPORT=redis 需要 stream_buffer=True；"
            "server/control/desktop 入口已默认开启"
        )
    if stream_buffer and transport is None:
        from ubismart.protocol.event_transport import build_event_transport

        transport = build_event_transport(settings)

    # A2 → A3：配置了内部 URL 时，运行生命周期走独立 Agent Server。
    if agent_client is None and str(settings.agent_internal_url or "").strip():
        from ubismart.control.agent_client import HttpAgentClient

        agent_client = HttpAgentClient(
            settings.agent_internal_url,
            settings.agent_internal_token,
            hmac_key=settings.agent_internal_hmac_key,
        )

    providers = ProviderService(
        settings,
        base_llm_providers=base_llm_providers,
        is_multi_user=is_multi_user,
        credentials=credential_store,
    )
    runtimes = LocalRuntimeRegistry(
        allow_write=allow_write,
        governor=governor,
        default_access=default_access,
        approval_mode=WEB_APPROVAL_MODE,
        max_runtimes=settings.web_max_runtimes or 1,
        max_per_user=settings.web_max_runtimes_per_user or 1,
        runtime_ttl=settings.web_runtime_ttl_s or 0,
        secret_store_for=providers.tenant_store,
    )
    gateway = AgentGateway(
        agent_client,
        providers,
        effective_access=runtimes.effective_access,
        allow_write=allow_write,
    )
    session_configs: dict[tuple[str, str], SessionConfig] = {}
    # 删除是 tombstone：不再出现在列表里，但审计/checkpoint 保留供追责。
    deleted_sessions: set[tuple[str, str]] = set()
    sessions_loaded: set[str] = set()
    registry_lock = threading.Lock()
    session_file_lock = threading.Lock()
    def _make_limiter(per_minute: int, prefix: str):
        """按配置构造内存或 Redis 固定窗口限流器；Redis 启动即探测，失败即报错。"""
        if str(settings.rate_limit_backend or "memory").lower() != "redis":
            return FixedWindowRateLimiter(per_minute=per_minute)
        url = str(
            settings.rate_limit_redis_url
            or settings.event_transport_url
            or ""
        ).strip()
        if not url:
            raise ValueError(
                "AGENT_RATE_LIMIT_BACKEND=redis 需要 "
                "AGENT_RATE_LIMIT_REDIS_URL（或 AGENT_EVENT_TRANSPORT_URL）"
            )
        import redis

        client = redis.Redis.from_url(url, decode_responses=True)
        try:
            client.ping()
        except Exception as exc:  # noqa: BLE001 - 启动即失败比限流失效好
            raise RuntimeError(
                f"Redis 限流后端不可用：{type(exc).__name__}: {exc}"
            ) from exc
        return RedisFixedWindowRateLimiter(
            client, per_minute=per_minute, prefix=prefix
        )

    limiter = _make_limiter(
        settings.web_rate_limit_per_min, "coding-agent:rate"
    )
    event_backend = (
        "redis"
        if transport is not None
        and type(transport).__name__ == "RedisStreamEventTransport"
        else ("memory" if transport is not None else "none")
    )
    rate_backend = (
        "redis"
        if isinstance(limiter, RedisFixedWindowRateLimiter)
        else "memory"
    )
    credential_backend = (
        "db-encrypted"
        if credential_store is not None
        and bool(getattr(credential_store, "key", b""))
        else ("keyring" if credential_store is None else "unconfigured")
    )
    app.state.collaboration = {
        "event_transport": event_backend,
        "rate_limit": rate_backend,
        "credentials": credential_backend,
        "shared_state": (
            event_backend == "redis"
            and rate_backend == "redis"
            and credential_backend == "db-encrypted"
        ),
    }
    catalog = SessionCatalog(
        tenants=tenants,
        tenant=lambda user: _tenant(user),
        default_access=default_access,
        control_store=control_store,
        control_db_url=control_db_url,
        session_configs=session_configs,
        deleted_sessions=deleted_sessions,
        sessions_loaded=sessions_loaded,
        registry_lock=registry_lock,
        session_file_lock=session_file_lock,
        db_status=lambda: app.state.control_db_status,
        mark_db_degraded=_mark_db_degraded,
    )


    def _tenant(user: AuthUser) -> WebTenant:
        """解析用户租户（含工作区根），失败映射为 400/503。"""
        try:
            tenant = tenants.for_user(user.name, org=user.tenant)
        except TenantError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 沙箱/目录不可用
            raise HTTPException(
                status_code=503,
                detail=f"工作区不可用：{type(exc).__name__}: {exc}",
            ) from exc
        providers.apply()
        return tenant

    def _rate_limit(user: AuthUser) -> None:
        """按用户名做分钟级限流；超限返回带 Retry-After 的 429。"""
        if limiter.allow(user.name):
            return
        retry = limiter.retry_after(user.name)
        raise HTTPException(
            status_code=429,
            detail="请求过于频繁",
            headers={"Retry-After": str(retry)},
        )

    login_limiter = _make_limiter(
        settings.web_login_rate_limit_per_min, "coding-agent:login-rate"
    )

    def _login_rate_limit(ip: str) -> None:
        """按来源 IP 限制登录尝试，抵御暴力破解。"""
        key = ip or "unknown"
        if login_limiter.allow(key):
            return
        retry = login_limiter.retry_after(key)
        raise HTTPException(
            status_code=429,
            detail={
                "code": "auth.rate_limited",
                "message": "登录尝试过于频繁，请稍后再试",
            },
            headers={"Retry-After": str(retry)},
        )

    csp_limiter = _make_limiter(
        settings.web_csp_report_rate_limit_per_min,
        "coding-agent:csp-report",
    )

    def _csp_rate_limit(ip: str) -> None:
        """按来源 IP 限制 CSP 违规上报，防止上报端点被刷。"""
        key = ip or "unknown"
        if csp_limiter.allow(key):
            return
        retry = csp_limiter.retry_after(key)
        raise HTTPException(
            status_code=429,
            detail={"code": "csp.rate_limited"},
            headers={"Retry-After": str(retry)},
        )

    async def _sweep_expired() -> None:
        """周期清理已完成的流缓冲与空闲 runtime（保留 5 分钟供重连）。"""
        now = time.monotonic()
        # 事件缓冲只用于重连，保留 5 分钟；比 runtime TTL 短，避免长跑服务的
        # 内存被已完成会话无限占用。
        stream_ttl = 300.0
        with registry_lock:
            for key, stream_entry in list(stream_manager.streams.items()):
                if stream_entry.done and now - stream_entry.updated > stream_ttl:
                    stream_manager.streams.pop(key, None)
        await runtimes.sweep(now=now)

    def _access_limit(user: AuthUser) -> str:
        """取账号级权限上限；无账号体系时默认 write_auto。"""
        if account_store is None:
            return ACCESS_WRITE_AUTO
        row = (
            account_store.get(user.user_id)
            if user.user_id
            else account_store.get_by_username(user.name)
        )
        return str(
            (row or {}).get("max_access_mode") or ACCESS_WRITE_AUTO
        )

    def _config_for(
        user: AuthUser,
        tenant: WebTenant,
        public_thread: str,
        *,
        create: bool = True,
    ) -> SessionConfig | None:
        """取会话配置，并按账号上限钳制 access_mode（只影响本次读取）。

        空串是旧语义（由 allow_write + approval_mode 决定），不改写；上限为
        write_auto 时无需钳制。管理员提高上限后，原会话仍可恢复自己的模式。
        """
        config = catalog.config_for(
            user, tenant, public_thread, create=create
        )
        if config is None:
            return None
        limit = _access_limit(user)
        # 空串是旧语义（由 allow_write + approval_mode 决定），不要改写；
        # 上限为 write_auto 时也没有需要钳制的东西。
        if not config.access_mode or limit == ACCESS_WRITE_AUTO:
            return config
        mode = clamp_access_mode(config.access_mode, limit)
        if mode != config.access_mode:
            # 只钳制本次读取；管理员提高上限后，原会话仍可恢复自己的模式。
            config = replace(config, access_mode=mode)
        return config

    def _effective_access(config: SessionConfig | None) -> str | None:
        """按服务端 allow_write 钳制后的实际权限模式。"""
        return runtimes.effective_access(config)

    def _new_runtime(
        tenant: WebTenant, config: SessionConfig | None = None
    ) -> Any:
        """为会话创建受配额约束的 runtime（超限抛 429）。"""
        return runtimes.new(tenant, config)

    def _ops_runtime(
        tenant: WebTenant, config: SessionConfig | None
    ) -> Any:
        """为快照/记忆/审计等宿主操作临时建 runtime，不占运行配额。"""
        return runtimes.ops(tenant, config)

    async def _drop_runtime(key: tuple[str, str], runtime: Any) -> None:
        """释放 runtime；正在流式执行时由流拥有者负责关闭。"""
        await runtimes.drop(key, runtime)

    def _capabilities(config: SessionConfig | None) -> dict[str, Any]:
        """向前端返回能力集（权限/上传/配额/成本/资料库等只读开关）。"""
        access = _effective_access(config)
        read_only = access == ACCESS_READ_ONLY
        return {
            "access_mode": access or "legacy",
            "read_only": read_only,
            "write_enabled": not read_only and bool(access),
            "execution_enabled": not read_only,
            "can_upload": True,
            "can_restore": True,
            "can_fork": True,
            "can_steer": True,
            "multi_user": is_multi_user,
            "server_write_enabled": allow_write,
            "workspace_registry": bool(
                settings.workspace_registry
                and workspace_store is not None
            ),
            "host_mode": settings.workspace_kind_default == "host",
            "workspace_upload_max_bytes": int(
                settings.workspace_upload_max_bytes
            ),
            # 前端打开历史会话时用于估算上下文占用。
            "context_max_chars": int(settings.context_max_chars),
            "context_max_tokens": int(settings.context_max_tokens),
            "desktop_mode": desktop_mode,
            "security_profile": settings.security_profile,
            "workspace": config.workspace if config is not None else "",
            "run_cost_budget_usd": float(
                settings.run_cost_budget_usd or 0.0
            ),
            "cost_alert_ratio": float(settings.cost_alert_ratio or 0.8),
            "max_upload_bytes": int(settings.web_max_upload_bytes),
            "max_upload_total_bytes": int(
                settings.web_max_upload_total_bytes
            ),
            "library_enabled": bool(settings.library_enabled),
            "library_search_mode": str(settings.library_search_mode),
        }

    # 最内层：把 /api/v1/* 重写为 /api/*，路由只注册一份。
    app.add_middleware(
        ApiVersionRewriteMiddleware,
        current=WEB_API_VERSION,
        deprecated=MIN_API_VERSION,
    )
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=settings.web_max_body_bytes,
        # 会话上传是多文件 multipart；请求体上限按累计配额 + 头部余量，
        # 单文件上限仍由路由逐文件校验。
        upload_max_bytes=(
            max(
                int(settings.web_max_upload_total_bytes),
                int(settings.web_max_upload_bytes),
            )
            + 1_048_576
        ),
        upload_paths=(*LIBRARY_UPLOAD_PATHS, *SKILL_UPLOAD_PATHS),
        workspace_upload_max_bytes=settings.workspace_upload_max_bytes,
    )
    app.add_middleware(
        FrontendVersionMiddleware, minimum=MIN_FRONTEND_VERSION
    )
    app.add_middleware(SecurityHeadersMiddleware, hsts=hsts)
    if cors_origins:
        # 企业账号用 Cookie 时，独立源站需要 credentials；静态 Bearer 不需要。
        app.add_middleware(
            StrictCORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=bool(settings.web_accounts_enabled),
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "Last-Event-ID",
                "X-Request-ID",
                "X-Frontend-Version",
                "X-CSRF-Token",
            ],
            expose_headers=[
                "X-Request-ID",
                "X-Thread-Id",
                "Retry-After",
                "WWW-Authenticate",
                "Deprecation",
                "Sunset",
            ],
            max_age=600,
        )
    from ubismart.platform.observability import configure_tracing

    otel_tracer = configure_tracing(settings)
    if otel_tracer is not None:
        app.add_middleware(TracingMiddleware, tracer=otel_tracer)
    # 放在 HttpMetrics 内层：只读拒绝也要计入指标。
    app.add_middleware(AuditorReadOnlyMiddleware)
    app.add_middleware(HttpMetricsMiddleware)
    # HTTP 请求是用户的主动动作；后台任务继承该确认上下文。
    app.add_middleware(ControlWriteConfirmationMiddleware)
    # 最后添加 = 最外层：保证 CORS/BodySize/Security 提前返回的错误也带 request id。
    app.add_middleware(RequestIdMiddleware)
    app.state.auth = auth
    app.state.tenants = tenants
    app.state.governor = governor
    app.state.desktop_mode = desktop_mode
    app.state.control_store = control_store
    app.state.control_db_status = control_db_status
    app.state.event_transport = transport
    app.state.agent_client = agent_client
    # 独立进程模式下由 control_server 在启动时用握手结果覆盖。
    app.state.agent_status = {
        "state": "in_process" if agent_client is None else "unknown"
    }
    if agent_client is not None:
        from ubismart.agent_protocol import check_compatibility

        async def _probe_agent_forever() -> None:
            """周期探测 A3 并更新 `app.state.agent_status`（不阻断启动）。"""
            while True:
                try:
                    meta = await agent_client.probe()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - A3 重启是预期状态
                    app.state.agent_status = {
                        "state": "unavailable",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                else:
                    compat = check_compatibility(meta)
                    app.state.agent_status = {
                        "state": "ok" if compat.ok else "incompatible",
                        "meta": meta.to_dict(),
                        "reason": compat.reason,
                        "warning": compat.warning,
                    }
                await asyncio.sleep(AGENT_PROBE_INTERVAL_S)

        async def _start_probe() -> None:
            """启动 A3 探测后台 task。"""
            app.state.agent_probe_task = asyncio.create_task(
                _probe_agent_forever(), name="agent-probe"
            )

        async def _stop_probe() -> None:
            """取消 A3 探测后台 task；关闭阶段吞掉取消与异常。"""
            task = getattr(app.state, "agent_probe_task", None)
            if task is None:
                return
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - 关闭阶段不再抛错
                pass

        app.router.on_startup.append(_start_probe)
        app.router.on_shutdown.append(_stop_probe)
    if control_store is not None:
        # FastAPI 新版本移除了 add_event_handler；router 的 on_shutdown 仍可用。
        app.router.on_shutdown.append(control_store.close)
    if owns_transport and transport is not None:
        app.router.on_shutdown.append(transport.close)
    if agent_client is not None:
        app.router.on_shutdown.append(agent_client.aclose)
    # 退出阶段不再等待可能仍阻塞在 WSL 命令上的宿主 IO 线程。
    from ubismart.platform.blocking import shutdown_host_executor

    app.router.on_shutdown.append(shutdown_host_executor)

    from ubismart.session.costs import CurrencyConfig

    currency = CurrencyConfig.from_settings(settings)
    install_frontend_routes(
        app,
        serve_frontend=serve_frontend,
        frontend_dir=frontend_dir,
        static_dir=static_dir,
        desktop_mode=desktop_mode,
        account_store=account_store,
        currency=currency,
    )

    def _reject_if_active(user: AuthUser, public_thread: str) -> None:
        """会话正在运行或挂起时拒绝变更类操作（回滚/改绑等），返回 409。"""
        if _get_entry(user.name, public_thread) is not None:
            raise HTTPException(
                status_code=409,
                detail="该会话正在运行或已挂起；请先结束/恢复再执行此操作",
            )

    def _config_and_tenant(
        user: AuthUser, public_thread: str
    ) -> tuple[WebTenant, SessionConfig | None]:
        """同时返回租户与会话配置（只读内存路径）。

        create=False 只读内存：会话目录首次 load 已由路由层用 to_thread
        完成，不能再在这里触发同步控制面 DB 调用；缺失时用审计索引反查工作区
        构造临时配置。
        """
        # create=False 只读内存：会话目录首次 load 已由路由层用 to_thread
        # 完成。不要再在这里触发同步控制面 DB 调用。
        tenant = _tenant(user)
        config = _config_for(user, tenant, public_thread, create=False)
        if config is None:
            workspace = catalog.audit_workspace(user, tenant, public_thread)
            if workspace:
                config = SessionConfig(
                    thread_id=public_thread,
                    workspace=workspace,
                    access_mode=default_access,
                )
        return tenant, config

    push_service = PushService(settings, control_store)

    def _lookup_runtime(
        user: str, public_thread: str
    ) -> RuntimeEntry | None:
        """按 (user, thread) 查 runtime 记录（加锁快照）。"""
        with registry_lock:
            return runtimes.get((user, public_thread))

    stream_manager = StreamManager(
        transport=transport,
        control_store=control_store,
        push_service=push_service,
        webhook_service=webhook_service,
        lookup_runtime=_lookup_runtime,
        drop_runtime=_drop_runtime,
    )
    _stream_guard = stream_manager.guard
    _stream_reserve = stream_manager.reserve
    _stream_release = stream_manager.release
    _start_stream = stream_manager.start
    _buffered_sse = stream_manager.buffered_sse
    _transport_sse = stream_manager.transport_sse
    _get_entry = stream_manager.get_entry
    _sse_response = stream_manager.sse_response

    async def _runtime_for_resume(
        user: AuthUser, public_thread: str
    ) -> tuple[tuple[str, str], Any, bool]:
        """为 resume 取得 runtime：复用活跃实例，否则从 checkpoint 重建。

        返回 (key, runtime, created)；`created=True` 让调用方在恢复失败时只
        清理本次新建的 runtime，避免误关别处的共享实例。
        """
        key = (user.name, public_thread)
        entry = _get_entry(*key)
        if entry is not None:
            return key, entry.runtime, False
        # 进程重启/TTL 清理后，从 per-user checkpoint 重建。
        tenant = _tenant(user)
        # 进程重启后首次恢复可能触发控制面读取；不要在事件循环线程里做 DB I/O。
        config = await asyncio.to_thread(
            _config_for, user, tenant, public_thread
        )
        runtime = _new_runtime(tenant, config)
        with registry_lock:
            runtimes.put(key, runtime)
        # created=True 让调用方在恢复失败时只清理本次新建的 runtime。
        return key, runtime, True

    def _local_audit_records(tenant: WebTenant) -> list[dict[str, Any]]:
        """本地运行没有 A3 HTTP，直接从租户审计目录取最近记录。"""
        from ubismart.audit import audit_files_by_day, read_records_many

        groups = audit_files_by_day(tenant.settings.resolved_audit_dir)
        paths: list[Any] = []
        for day in sorted(groups)[-2:]:
            paths.extend(groups[day])
        return [
            record.model_dump(exclude_none=True)
            for record in read_records_many(paths, limit=500)
        ]

    async def _flush_audit(
        user: AuthUser, tenant: WebTenant, config: Any
    ) -> None:
        """运行终态后把审计幂等写入控制面索引与用量表。"""
        if control_store is None:
            return
        try:
            if agent_client is not None:
                data = await agent_client.json_request(
                    gateway.context(
                        user, tenant, config, include_keys=False
                    ),
                    "GET",
                    "/v1/audit",
                    params={"limit": 500},
                )
                records = list(data.get("records", []))
            else:
                records = await asyncio.to_thread(
                    _local_audit_records, tenant
                )
            await asyncio.to_thread(
                control_store.index_audit,
                user.name,
                records,
                usage_tenant=user.tenant,
                usage_user=user.name,
            )
        except Exception:  # noqa: BLE001 - 索引失败不影响运行
            _LOG.warning("终态审计索引回写失败", exc_info=True)

    def _bind_workspace(
        user: AuthUser, workspace_id: str
    ) -> dict[str, Any]:
        """校验工作区归属与状态后返回其记录（用于会话绑定）。

        只允许绑定当前用户名下、状态 active 的工作区，防止跨用户改绑。
        """
        if not settings.workspace_registry:
            raise HTTPException(
                status_code=400, detail="工作区注册表未启用"
            )
        if workspace_store is None:
            raise HTTPException(
                status_code=503,
                detail="工作区注册表需要可用的控制面数据库",
            )
        row = workspace_store.get(workspace_id)
        if (
            row is None
            or row.get("tenant") != user.name
            or row.get("owner") != user.name
        ):
            raise HTTPException(status_code=404, detail="工作区不存在")
        if row.get("status") != "active":
            raise HTTPException(
                status_code=409,
                detail=f"工作区尚未就绪：{row.get('status')}",
            )
        return row

    consent_token = str(settings.consent_bridge_token or "").strip()
    if desktop_mode and consent_token:
        from ubismart.web.consent_bridge import register_consent_bridge

        register_consent_bridge(app, token=consent_token)

    register_all_routes(
        app,
        RouteContext(
            settings=settings,
            tenants=tenants,
            tenant=_tenant,
            providers=providers,
            config_for=_config_for,
            config_for_and_tenant=_config_and_tenant,
            capabilities=_capabilities,
            default_access=default_access,
            desktop_mode=desktop_mode,
            csp_rate_limit=_csp_rate_limit,
            currency=currency,
            auth=auth,
            account_store=account_store,
            session_store=session_store,
            control_store=control_store,
            rate_limit=_rate_limit,
            login_rate_limit=_login_rate_limit,
            auth_events=auth_events,
            oidc_client=oidc_client,
            oidc_states=oidc_states,
            mfa_store=mfa_store,
            mfa_challenges=mfa_challenges,
            password_resets=password_resets,
            approval_store=approval_store,
            workspace_store=workspace_store,
            push_service=push_service,
            webhook_service=webhook_service,
            share_store=share_store,
            api_token_store=api_token_store,
            sweep_expired=_sweep_expired,
            catalog=catalog,
            effective_access=_effective_access,
            runtimes=runtimes,
            reject_if_active=_reject_if_active,
            reject_if_db_degraded=_reject_if_db_degraded,
            bind_workspace=_bind_workspace,
            gateway=gateway,
            agent_client=agent_client,
            idempotency=idempotency,
            run_leases=run_leases,
            app_instance_id=app_instance_id,
            client_source=client_source,
            stream_buffer=stream_buffer,
            transport=transport,
            stream_manager=stream_manager,
            stream_guard=_stream_guard,
            stream_reserve=_stream_reserve,
            stream_release=_stream_release,
            start_stream=_start_stream,
            buffered_sse=_buffered_sse,
            transport_sse=_transport_sse,
            sse_response=_sse_response,
            get_entry=_get_entry,
            runtime_for_resume=_runtime_for_resume,
            new_runtime=_new_runtime,
            ops_runtime=_ops_runtime,
            audit_flush=_flush_audit,
            access_limit=_access_limit,
            allow_write=allow_write,
            is_multi_user=is_multi_user,
            base_llm_providers=base_llm_providers,
            registry_lock=registry_lock,
            session_configs=session_configs,
            deleted_sessions=deleted_sessions,
            record_approval=(
                _record_approval if approval_store is not None else None
            ),
            skill_service=skill_service,
            skills_max_package_bytes=int(
                settings.skills_max_package_bytes
            ),
        ),
    )

    return app
