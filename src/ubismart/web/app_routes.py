"""A2 路由总装：把 `create_app` 里的 30+ 个领域路由按顺序注册。

从 `web/app.py` 拆出，只做职责归类，行为与注册顺序未改动。各路由的依赖
（租户解析、限流、会话目录、Agent 代理）仍由 `create_app` 构造后注入。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI

from ubismart.web.routes.admin import AdminDeps, register_admin_routes
from ubismart.web.routes.admin_skills import (
    AdminSkillDeps,
    register_admin_skill_routes,
)
from ubismart.web.routes.auth import AuthRouteDeps, register_auth_routes
from ubismart.web.routes.compact import CompactDeps, register_compact_routes
from ubismart.web.routes.desktop import DesktopDeps, register_desktop_routes
from ubismart.web.routes.library import LibraryDeps, register_library_routes
from ubismart.web.routes.notifications import (
    NotificationDeps,
    register_notification_routes,
)
from ubismart.web.routes.ops import OpsDeps, register_ops_routes
from ubismart.web.routes.providers import ProviderDeps, register_provider_routes
from ubismart.web.routes.push import PushDeps, register_push_routes
from ubismart.web.routes.runs import RunDeps, register_run_routes
from ubismart.web.routes.sessions import SessionDeps, register_session_routes
from ubismart.web.routes.shares import ShareDeps, register_share_routes
from ubismart.web.routes.snapshots import SnapshotDeps, register_snapshot_routes
from ubismart.web.routes.system import SystemDeps, register_system_routes
from ubismart.web.routes.tokens import TokenDeps, register_token_routes
from ubismart.web.routes.uploads import UploadDeps, register_upload_routes
from ubismart.web.routes.webhooks import WebhookDeps, register_webhook_routes
from ubismart.web.routes.workspace import (
    WorkspaceDeps,
    register_workspace_routes,
)
from ubismart.web.routes.workspaces import (
    WorkspaceRegistryDeps,
    register_workspace_registry_routes,
)
from ubismart.web.sse import event_key
from ubismart.web.transcripts import load_transcript


@dataclass(frozen=True)
class RouteContext:
    """路由注册所需的全部依赖；由 `create_app` 构造。"""

    settings: Any
    tenants: Any
    tenant: Callable[[Any], Any]
    providers: Any
    config_for: Callable[..., Any]
    config_for_and_tenant: Callable[..., tuple[Any, Any]]
    capabilities: Callable[..., dict[str, Any]]
    default_access: str | None
    desktop_mode: bool
    csp_rate_limit: Callable[[str], None]
    currency: Any
    auth: Any
    account_store: Any
    session_store: Any
    control_store: Any
    rate_limit: Callable[[Any], None]
    login_rate_limit: Callable[[str], None]
    auth_events: Any
    oidc_client: Any
    oidc_states: Any
    mfa_store: Any
    mfa_challenges: Any
    password_resets: Any
    approval_store: Any
    workspace_store: Any
    push_service: Any
    webhook_service: Any
    share_store: Any
    api_token_store: Any
    sweep_expired: Callable[[], Awaitable[None]]
    catalog: Any
    effective_access: Callable[..., Any]
    runtimes: Any
    reject_if_active: Callable[..., None]
    reject_if_db_degraded: Callable[[], None]
    bind_workspace: Callable[..., dict[str, Any]]
    gateway: Any
    agent_client: Any
    idempotency: Any
    run_leases: Any
    app_instance_id: str
    client_source: str
    stream_buffer: bool
    transport: Any
    stream_manager: Any
    stream_guard: Any
    stream_reserve: Any
    stream_release: Any
    start_stream: Any
    buffered_sse: Any
    transport_sse: Any
    sse_response: Any
    get_entry: Any
    runtime_for_resume: Callable[..., Awaitable[tuple[Any, Any, bool]]]
    new_runtime: Callable[..., Any]
    ops_runtime: Callable[..., Any]
    audit_flush: Callable[..., Awaitable[None]]
    access_limit: Callable[[Any], str]
    allow_write: bool
    is_multi_user: bool
    base_llm_providers: str
    registry_lock: Any
    session_configs: dict[tuple[str, str], Any]
    deleted_sessions: set[tuple[str, str]]
    record_approval: Callable[..., None] | None
    skill_service: Any
    skills_max_package_bytes: int


def register_all_routes(app: FastAPI, ctx: RouteContext) -> None:
    """按固定顺序把各领域路由注册到 app。

    顺序即语义：系统/认证/管理排在前面，运行与流式相关在后；每个注册器
    接收一个 `*Deps` 数据类，只拿到自己需要的依赖，避免持有整张上下文。
    行为与历史 `create_app` 内的注册顺序保持一致。
    """
    settings = ctx.settings
    register_system_routes(
        app,
        SystemDeps(
            settings=settings,
            tenants=ctx.tenants,
            tenant=ctx.tenant,
            tenant_store=ctx.providers.tenant_store,
            provider_rows=ctx.providers.rows,
            config_for=ctx.config_for,
            capabilities=ctx.capabilities,
            default_access=ctx.default_access,
            desktop_mode=ctx.desktop_mode,
            csp_rate_limit=ctx.csp_rate_limit,
        ),
    )

    register_auth_routes(
        app,
        AuthRouteDeps(
            settings=settings,
            auth=ctx.auth,
            accounts=ctx.account_store,
            sessions=ctx.session_store,
            control_store=ctx.control_store,
            rate_limit=ctx.rate_limit,
            login_rate_limit=ctx.login_rate_limit,
            auth_events=ctx.auth_events,
            currency=ctx.currency,
            oidc_client=ctx.oidc_client,
            oidc_states=ctx.oidc_states,
            oidc_enabled=bool(settings.oidc_enabled),
            mfa_store=ctx.mfa_store,
            mfa_challenges=ctx.mfa_challenges,
            mfa_enabled=bool(settings.mfa_enabled),
            mfa_issuer=str(settings.mfa_issuer or "CodingAgent"),
            mfa_window_steps=int(settings.mfa_window_steps or 1),
            mfa_max_attempts=int(settings.mfa_max_attempts or 5),
            mfa_challenge_ttl_s=int(settings.mfa_challenge_ttl_s or 300),
            password_resets=ctx.password_resets,
        ),
    )

    register_admin_routes(
        app,
        AdminDeps(
            settings=settings,
            accounts=ctx.account_store,
            sessions=ctx.session_store,
            control_store=ctx.control_store,
            provider_rows=ctx.providers.rows,
            user_store=ctx.providers.user_store,
            auth_events=ctx.auth_events,
            currency=ctx.currency,
            approvals=ctx.approval_store,
            mfa=ctx.mfa_store,
            workspace_store=ctx.workspace_store,
        ),
    )

    register_admin_skill_routes(
        app,
        AdminSkillDeps(
            service=ctx.skill_service,
            enabled=ctx.skill_service is not None,
            max_package_bytes=ctx.skills_max_package_bytes,
        ),
    )

    register_push_routes(
        app,
        PushDeps(push=ctx.push_service, rate_limit=ctx.rate_limit),
    )
    register_token_routes(
        app,
        TokenDeps(tokens=ctx.api_token_store, rate_limit=ctx.rate_limit),
    )
    register_webhook_routes(
        app,
        WebhookDeps(service=ctx.webhook_service, rate_limit=ctx.rate_limit),
    )
    register_notification_routes(
        app,
        NotificationDeps(
            control_store=ctx.control_store,
            rate_limit=ctx.rate_limit,
        ),
    )

    register_provider_routes(
        app,
        ProviderDeps(
            settings=settings,
            allow_write=ctx.allow_write,
            is_multi_user=ctx.is_multi_user,
            base_llm_providers=ctx.base_llm_providers,
            profiles_path=ctx.providers.profiles_path,
            apply_profiles=ctx.providers.apply,
            resolve_provider=ctx.providers.resolve,
            user_store=ctx.providers.user_store,
            rate_limit=ctx.rate_limit,
            provider_rows=ctx.providers.rows,
        ),
    )

    register_workspace_registry_routes(
        app,
        WorkspaceRegistryDeps(
            rate_limit=ctx.rate_limit,
            store=ctx.workspace_store,
            enabled=bool(settings.workspace_registry),
            settings=settings,
            agent_client=ctx.agent_client,
            idempotency=ctx.idempotency,
        ),
    )

    register_session_routes(
        app,
        SessionDeps(
            tenant=ctx.tenant,
            sweep_expired=ctx.sweep_expired,
            load_configs=ctx.catalog.load,
            config_for=ctx.config_for,
            set_config=ctx.catalog.set_config,
            persist_configs=ctx.catalog.persist,
            effective_access=ctx.effective_access,
            capabilities=ctx.capabilities,
            reject_deleted=ctx.catalog.reject_deleted,
            reject_active=ctx.reject_if_active,
            reject_db_degraded=ctx.reject_if_db_degraded,
            rate_limit=ctx.rate_limit,
            resolve_workspace=lambda name, ws: ctx.tenants.resolve_workspace(
                name, ws
            ),
            bind_workspace=ctx.bind_workspace,
            registry_enabled=bool(settings.workspace_registry),
            validate_provider=lambda tenant, user, provider: (
                ctx.providers.validate(
                    tenant.settings,
                    ctx.providers.user_store(user),
                    provider,
                )
            ),
            agent_json=ctx.gateway.json,
            ops_runtime=ctx.ops_runtime,
            agent_client=ctx.agent_client,
            allow_write=ctx.allow_write,
            registry_lock=ctx.registry_lock,
            session_configs=ctx.session_configs,
            deleted_sessions=ctx.deleted_sessions,
            runtimes=ctx.runtimes,
            access_limit=ctx.access_limit,
            control_store=ctx.control_store,
        ),
    )

    register_workspace_routes(
        app,
        WorkspaceDeps(
            tenant=ctx.tenant,
            rate_limit=ctx.rate_limit,
            resolve_workspace=lambda name, ws: ctx.tenants.resolve_workspace(
                name, ws
            ),
            reject_deleted=ctx.catalog.reject_deleted,
            config_for=ctx.config_for,
            agent_json=ctx.gateway.json,
            agent_failure=ctx.gateway.failure,
            agent_client=ctx.agent_client,
            default_access=ctx.default_access,
            allow_write=ctx.allow_write,
            desktop_mode=ctx.desktop_mode,
            settings=settings,
            agent_raw=ctx.gateway.raw,
        ),
    )

    register_upload_routes(
        app,
        UploadDeps(
            settings=settings,
            tenant=ctx.tenant,
            rate_limit=ctx.rate_limit,
            config_for=ctx.config_for,
            set_config=ctx.catalog.set_config,
            reject_active=ctx.reject_if_active,
            reject_deleted=ctx.catalog.reject_deleted,
            agent_client=ctx.agent_client,
            agent_upload=ctx.gateway.upload,
            agent_json=ctx.gateway.json,
            ops_runtime=ctx.ops_runtime,
            workspace_uploaded_bytes=ctx.catalog.workspace_uploaded_bytes,
            idempotency=ctx.idempotency,
        ),
    )

    register_library_routes(
        app,
        LibraryDeps(
            settings=settings,
            tenant=ctx.tenant,
            rate_limit=ctx.rate_limit,
            agent_client=ctx.agent_client,
            agent_library_upload=ctx.gateway.library_upload,
            agent_library_json=ctx.gateway.library_json,
            ops_runtime=ctx.ops_runtime,
        ),
    )

    register_ops_routes(
        app,
        OpsDeps(
            tenant=ctx.tenant,
            sweep_expired=ctx.sweep_expired,
            load_configs=ctx.catalog.load,
            config_for=ctx.config_for,
            deleted_sessions=ctx.deleted_sessions,
            agent_client=ctx.agent_client,
            agent_json=ctx.gateway.json,
            ops_runtime=ctx.ops_runtime,
            rate_limit=ctx.rate_limit,
            get_entry=ctx.get_entry,
            control_store=ctx.control_store,
            run_leases=ctx.run_leases,
            idempotency=ctx.idempotency,
        ),
    )

    register_snapshot_routes(
        app,
        SnapshotDeps(
            config_and_tenant=ctx.config_for_and_tenant,
            reject_active=ctx.reject_if_active,
            agent_client=ctx.agent_client,
            agent_json=ctx.gateway.json,
            ops_runtime=ctx.ops_runtime,
            set_config=ctx.catalog.set_config,
            effective_access=ctx.effective_access,
        ),
    )
    register_share_routes(
        app,
        ShareDeps(
            shares=ctx.share_store,
            config_and_tenant=ctx.config_for_and_tenant,
            load_transcript=load_transcript,
            rate_limit=ctx.rate_limit,
            control_store=ctx.control_store,
        ),
    )

    register_run_routes(
        app,
        RunDeps(
            settings=settings,
            client_source=ctx.client_source,
            stream_buffer=ctx.stream_buffer,
            transport=ctx.transport,
            streams=ctx.stream_manager.streams,
            registry_lock=ctx.registry_lock,
            runtimes=ctx.runtimes,
            rate_limit=ctx.rate_limit,
            sweep_expired=ctx.sweep_expired,
            tenant=ctx.tenant,
            config_for=ctx.config_for,
            set_config=ctx.catalog.set_config,
            reject_deleted=ctx.catalog.reject_deleted,
            agent_client=ctx.agent_client,
            agent_context=ctx.gateway.context,
            agent_failure=ctx.gateway.failure,
            proxy_agent=ctx.gateway.proxy,
            stream_guard=ctx.stream_guard,
            stream_reserve=ctx.stream_reserve,
            stream_release=ctx.stream_release,
            start_stream=ctx.start_stream,
            buffered_sse=ctx.buffered_sse,
            sse_response=ctx.sse_response,
            get_entry=ctx.get_entry,
            runtime_for_resume=ctx.runtime_for_resume,
            new_runtime=ctx.new_runtime,
            event_key=event_key,
            transport_sse=ctx.transport_sse,
            ops_runtime=ctx.ops_runtime,
            run_leases=ctx.run_leases,
            lease_owner=ctx.app_instance_id,
            lease_ttl_s=int(settings.run_lease_ttl_s or 900),
            audit_flush=ctx.audit_flush,
            idempotency=ctx.idempotency,
            control_store=ctx.control_store,
            quota_reserve_tokens=int(settings.web_quota_reserve_tokens or 0),
            usd_to_cny=float(settings.usd_to_cny or 1),
            quota_owner=ctx.app_instance_id,
            quota_ttl_s=int(settings.quota_reservation_ttl_s or 3600),
            approvals=ctx.approval_store,
            four_eyes_min_level=(
                int(settings.approval_four_eyes_min_level or 0)
                if settings.approval_four_eyes
                else 0
            ),
            record_approval=ctx.record_approval,
            push=ctx.push_service,
            webhooks=ctx.webhook_service,
        ),
    )

    register_desktop_routes(
        app,
        DesktopDeps(
            app=app,
            desktop_mode=ctx.desktop_mode,
            registry_lock=ctx.registry_lock,
            runtimes=ctx.runtimes,
            tenants=ctx.tenants,
        ),
    )

    register_compact_routes(
        app,
        CompactDeps(
            config_and_tenant=ctx.config_for_and_tenant,
            reject_active=ctx.reject_if_active,
            agent_client=ctx.agent_client,
            agent_json=ctx.gateway.json,
            set_config=ctx.catalog.set_config,
            effective_access=ctx.effective_access,
            ops_runtime=ctx.ops_runtime,
        ),
    )
