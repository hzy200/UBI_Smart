"""企业管理员 API：账号、配额、上游 Key、用量、工作区共享与四眼审批。

路由组与鉴权（依赖定义见 `web/dependencies.py`；CSRF/来源校验由认证依赖
`current_user` 统一执行，前端隐藏入口不构成授权）：

- 账号/配额/密钥写入、工作区共享、MFA 重置：`AdminDep`（owner/admin）。
- 账号/审计/用量/部署级 Provider/健康只读：`AuditorDep`（只读角色可看）。
- 四眼审批决定与推送：`ApproverDep`；审批历史只读：`ApprovalReadDep`。

列表/统计按 `admin.tenant` 过滤；按 `user_id` 定位的账号端点以目标账号
所属租户为准。密钥只写不读，响应只回 `has_key`/`last4`；审计的可信源是
各租户本地哈希链，`control_store` 只是查询索引。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ubismart.config import Settings
from ubismart.control.accounts import AccountError
from ubismart.control.approvals import SelfApprovalError
from ubismart.platform.observability import inc, snapshot
from ubismart.platform.secrets_store import SecretStoreUnavailable
from ubismart.protocol.sse_stream import sse_headers, with_heartbeat
from ubismart.session.costs import CurrencyConfig
from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import (
    AdminDep,
    ApprovalReadDep,
    ApproverDep,
    AuditorDep,
)
from ubismart.web.version import WEB_API_VERSION


class CreateUserRequest(BaseModel):
    """新建企业账号的请求体。

    `role` 刻意不包含 `owner`：所有权只能由既有 owner 经 update 授予，
    防止新建账号即抢占租户所有权。`max_access_mode` 是该账号的会话权限上限。
    """

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=8, max_length=200)
    email: str = Field(default="", max_length=255)
    # owner 只能由现有 owner 通过 update 产生，避免新建即抢所有权。
    role: str = Field(
        default="member", pattern="^(admin|approver|auditor|member)$"
    )
    max_access_mode: str = Field(
        default="write_auto", pattern="^(read_only|write_ask|write_auto)$"
    )


class UpdateUserRequest(BaseModel):
    """更新账号状态/角色/权限上限；`role` 在此允许提升为 `owner`。

    字段为 `None` 表示不修改。禁用或降级最后一个 owner 会被拒绝（409），
    避免租户失去管理入口。
    """

    status: str | None = Field(default=None, pattern="^(active|disabled)$")
    role: str | None = Field(
        default=None, pattern="^(owner|admin|approver|auditor|member)$"
    )
    max_access_mode: str | None = Field(
        default=None, pattern="^(read_only|write_ask|write_auto)$"
    )
    email: str | None = Field(default=None, max_length=255)


class ResetPasswordRequest(BaseModel):
    """管理员重置用户密码的请求体；成功后吊销该用户全部会话。"""

    password: str = Field(min_length=8, max_length=200)


class QuotaRequest(BaseModel):
    """按用户/日的 token 与人民币额度；`enabled=False` 表示不启用限额。"""

    daily_tokens: int = Field(default=0, ge=0)
    daily_cost_cny: float = Field(default=0.0, ge=0)
    enabled: bool = False


class ProviderKeyRequest(BaseModel):
    """设置上游 provider Key 的请求体；Key 只写不读、不回显。"""

    api_key: str = Field(min_length=1, max_length=500)


class ApprovalDecisionRequest(BaseModel):
    """单条四眼审批决定；`reason` 随审批记录留存，仅作说明。"""

    approved: bool
    reason: str = Field(default="", max_length=500)


class BatchApprovalRequest(BaseModel):
    """批量审批决定；逐条应用，单条失败不影响其余条目。"""

    ids: list[str] = Field(min_length=1, max_length=200)
    approved: bool


class WorkspaceAclRequest(BaseModel):
    """工作区只读共享请求。

    目前只支持 `read`：写入/执行权限必须由 workspace.owner 自己完成。
    """

    grantee: str = Field(min_length=1, max_length=128)
    # 目前只支持只读共享；写入/执行必须由 workspace.owner 自己做。
    permission: Literal["read"] = "read"


@dataclass(frozen=True)
class AdminDeps:
    """管理员路由的注入依赖集合。

    可选字段为 `None` 表示对应后端未启用：路由据此返回 503 或空结果降级。
    各 `Callable` 由 app 注入，路由模块不直接访问控制面/密钥环实现。
    """

    settings: Settings
    accounts: Any | None
    sessions: Any | None
    control_store: Any | None
    provider_rows: Callable[[Settings, Any], list[dict[str, Any]]]
    user_store: Callable[[AuthUser], Any]
    auth_events: Any | None = None
    currency: CurrencyConfig = CurrencyConfig()
    # RFC-0004：四眼审批队列与管理员 MFA 重置；None = 未启用。
    approvals: Any | None = None
    mfa: Any | None = None
    # RFC-0001 工作区注册表；None = 未启用，ACL 端点返回 503。
    workspace_store: Any | None = None


def _usage_view(row: dict[str, Any], currency: CurrencyConfig) -> dict[str, Any]:
    """把 USD 记账字段换算成展示货币，返回新 dict（不修改入参）。

    追加 `cost_cny`/`billed_cny` 与 `currency`。配额判断仍由服务端按美元完成，
    这里只是展示换算。
    """
    item = dict(row)
    item["cost_cny"] = float(currency.from_usd(item.get("cost_usd", 0)))
    item["billed_cny"] = float(
        currency.from_usd(item.get("billed_usd", 0))
    )
    item["currency"] = currency.code
    return item


class _EmptyStore:
    """只读空密钥存储：用于部署级 provider 列表，避免暴露任何用户密钥。"""

    def get(self, name: str) -> str:
        """始终返回空串，表示该 provider 没有配置密钥。"""
        return ""

    def has(self, name: str) -> bool:
        """始终返回 `False`，不泄露任何用户是否配置过密钥。"""
        return False


def _day(text: str, fallback: date) -> date:
    """解析 `YYYY-MM-DD`；空或非法值回退到 `fallback`，不抛异常。

    用量查询用它把可选日期参数收敛成合法日期，非法输入按默认窗口处理。
    """
    try:
        return datetime.strptime(str(text), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return fallback


def _epoch(value: str, *, end_of_day: bool = False) -> str:
    """日期/ISO → epoch 秒字符串；空或非法值返回空串（= 不过滤）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        if len(text) == 10:
            parsed = datetime.strptime(text, "%Y-%m-%d").replace(
                tzinfo=UTC
            )
            if end_of_day:
                parsed += timedelta(days=1, seconds=-1)
            return str(int(parsed.timestamp()))
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return str(int(parsed.timestamp()))
    except ValueError:
        return ""


def _accounts(deps: AdminDeps):
    """返回账号后端；未启用时 503（fail closed，不静默返回空集合）。"""
    if deps.accounts is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "auth.accounts_disabled",
                "message": "账号后端未启用",
            },
        )
    return deps.accounts


def _account(deps: AdminDeps, user_id: str) -> dict[str, Any]:
    """按 id 取账号；不存在时 404。账号主键全局唯一，租户隔离由各端点负责。"""
    row = _accounts(deps).get(user_id)
    if row is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    return row


def _workspace_store(deps: AdminDeps):
    """返回工作区注册表；未启用或控制面数据库不可用时 503。"""
    if deps.workspace_store is None:
        raise HTTPException(
            status_code=503,
            detail="工作区注册表未启用或控制面数据库不可用",
        )
    return deps.workspace_store


def _workspace_in_tenant(
    deps: AdminDeps, workspace_id: str, admin: AuthUser
) -> dict:
    """取工作区并校验其 owner 与管理员同租户。

    跨租户或不存在都按 404 处理（而非 403），避免泄露对象是否存在。
    """
    row = _workspace_store(deps).get(workspace_id)
    if row is None:
        raise HTTPException(status_code=404, detail="工作区不存在")
    owner = _accounts(deps).get_by_username(row["owner"])
    if owner is None or owner.get("tenant") != admin.tenant:
        # 不跨账号租户管理别人的工作区。
        raise HTTPException(status_code=404, detail="工作区不存在")
    return row


def _register_list_users(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/users`：列出本租户账号（AuditorDep 可读）。"""

    @app.get("/api/admin/users")
    async def list_users(admin: AuditorDep) -> dict:
        """返回本租户全部账号；`accounts.list` 已剥离密码哈希等敏感字段。"""
        return {"users": _accounts(deps).list(deps.settings.web_account_tenant)}

def _register_create_user(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `POST /api/admin/users`：新建账号（AdminDep）。"""

    @app.post("/api/admin/users")
    async def create_user(payload: CreateUserRequest, admin: AdminDep) -> dict:
        """新建账号并绑定当前租户；用户名冲突抛 `AccountError` → 409。"""
        try:
            row = _accounts(deps).create(
                payload.username,
                payload.password,
                email=payload.email,
                role=payload.role,
                max_access_mode=payload.max_access_mode,
                tenant=deps.settings.web_account_tenant,
            )
        except AccountError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"user": row}

def _register_update_user(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `PATCH /api/admin/users/{user_id}`：改状态/角色（AdminDep）。"""

    @app.patch("/api/admin/users/{user_id}")
    async def update_user(
        user_id: str, payload: UpdateUserRequest, admin: AdminDep
    ) -> dict:
        """更新账号；禁用或降级最后一个 owner 返回 409，其它校验失败 422。

        禁用成功后立即吊销该用户全部会话，避免旧 Cookie 继续生效。
        """
        existing = _account(deps, user_id)
        if existing["role"] == "owner" and (
            payload.status == "disabled"
            or (payload.role is not None and payload.role != "owner")
        ):
            if _accounts(deps).count_active_owners(existing["tenant"]) <= 1:
                raise HTTPException(
                    status_code=409,
                    detail="不能禁用或降级最后一个 owner",
                )
        try:
            row = _accounts(deps).update(
                user_id,
                status=payload.status,
                role=payload.role,
                email=payload.email,
                max_access_mode=payload.max_access_mode,
            )
        except AccountError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if payload.status == "disabled" and deps.sessions is not None:
            deps.sessions.revoke_user(user_id)
        return {"user": row}

def _register_reset_password(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `POST /api/admin/users/{user_id}/reset-password`（AdminDep）。"""

    @app.post("/api/admin/users/{user_id}/reset-password")
    async def reset_password(
        user_id: str, payload: ResetPasswordRequest, admin: AdminDep
    ) -> dict:
        """管理员直接重设密码；成功后吊销该用户全部会话。"""
        _account(deps, user_id)
        try:
            _accounts(deps).reset_password(user_id, payload.password)
        except AccountError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if deps.sessions is not None:
            deps.sessions.revoke_user(user_id)
        return {"ok": True}

def _register_get_quota(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/users/{user_id}/quotas`（AuditorDep 只读）。"""

    @app.get("/api/admin/users/{user_id}/quotas")
    async def get_quota(user_id: str, admin: AuditorDep) -> dict:
        """返回目标账号的额度与今日用量；控制面数据库缺失时 503。"""
        row = _account(deps, user_id)
        if deps.control_store is None:
            raise HTTPException(status_code=503, detail="控制面数据库不可用")
        today = datetime.now(UTC).date().isoformat()
        usage = deps.control_store.get_usage_day(
            row["tenant"], row["username"], today
        )
        return {
            "quota": deps.control_store.get_quota(
                row["tenant"], row["username"]
            ),
            "usage": _usage_view(usage, deps.currency),
        }

def _register_save_quota(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `PUT /api/admin/users/{user_id}/quotas`（AdminDep）。"""

    @app.put("/api/admin/users/{user_id}/quotas")
    async def save_quota(
        user_id: str, payload: QuotaRequest, admin: AdminDep
    ) -> dict:
        """写入目标账号的每日额度，并记录操作人 `admin.name`。"""
        row = _account(deps, user_id)
        if deps.control_store is None:
            raise HTTPException(status_code=503, detail="控制面数据库不可用")
        quota = deps.control_store.set_quota(
            row["tenant"],
            row["username"],
            daily_tokens=payload.daily_tokens,
            daily_cost_cny=payload.daily_cost_cny,
            enabled=payload.enabled,
            updated_by=admin.name,
        )
        return {"quota": quota}

def _register_user_providers(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/users/{user_id}/providers`（AuditorDep 只读）。"""

    @app.get("/api/admin/users/{user_id}/providers")
    async def user_providers(user_id: str, admin: AuditorDep) -> dict:
        """列出目标账号可用 provider 的配置状态；只回 `has_key`/`last4`。"""
        row = _account(deps, user_id)
        target = AuthUser(
            name=row["username"],
            user_id=row["id"],
            tenant=row["tenant"],
            role=row["role"],
        )
        store = deps.user_store(target)
        providers = deps.provider_rows(deps.settings, store)
        return {
            "providers": [
                {
                    "provider": item.get("name", ""),
                    "model": item.get("model", ""),
                    "base_url": item.get("base_url", ""),
                    "has_key": bool(item.get("has_key")),
                    "last4": item.get("last4", ""),
                }
                for item in providers
            ]
        }

def _register_save_provider_key(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `PUT /api/admin/users/{user_id}/providers/{provider}`（AdminDep）。"""

    @app.put("/api/admin/users/{user_id}/providers/{provider}")
    async def save_provider_key(
        user_id: str,
        provider: str,
        payload: ProviderKeyRequest,
        admin: AdminDep,
    ) -> dict:
        """为目标账号写入上游 Key（加密落库）；未知 provider 404，密钥后端
        不可用 503。响应只返回后四位，绝不回显明文。"""
        row = _account(deps, user_id)
        target = AuthUser(
            name=row["username"],
            user_id=row["id"],
            tenant=row["tenant"],
            role=row["role"],
        )
        store = deps.user_store(target)
        available = {
            str(item.get("name") or "")
            for item in deps.provider_rows(deps.settings, store)
        }
        if provider not in available:
            raise HTTPException(status_code=404, detail="provider 不存在")
        try:
            if hasattr(store, "set"):
                store.set(provider, payload.api_key)
            else:  # pragma: no cover - 适配器都应实现 set
                raise HTTPException(status_code=503, detail="密钥存储不可用")
        except SecretStoreUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 加密/主密钥错误
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        last4 = payload.api_key[-4:]
        getter = getattr(store, "last4", None)
        if callable(getter):
            last4 = str(getter(provider) or last4)
        return {"ok": True, "last4": last4}

def _register_delete_provider_key(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `DELETE /api/admin/users/{user_id}/providers/{provider}`（AdminDep）。"""

    @app.delete("/api/admin/users/{user_id}/providers/{provider}")
    async def delete_provider_key(
        user_id: str, provider: str, admin: AdminDep
    ) -> dict:
        """删除目标账号的 provider Key；密钥后端不可用时 503。"""
        row = _account(deps, user_id)
        target = AuthUser(
            name=row["username"],
            user_id=row["id"],
            tenant=row["tenant"],
            role=row["role"],
        )
        store = deps.user_store(target)
        try:
            store.delete(provider)
        except SecretStoreUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"ok": True}

def _register_deployment_providers(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/providers`：部署级 provider 列表（AuditorDep）。"""

    @app.get("/api/admin/providers")
    async def deployment_providers(admin: AuditorDep) -> dict:
        """用空密钥存储列出部署配置；`has_key` 恒为假、`last4` 恒为空。"""
        rows = deps.provider_rows(deps.settings, _EmptyStore())
        return {
            "providers": [
                {
                    "provider": item.get("name", ""),
                    "model": item.get("model", ""),
                    "base_url": item.get("base_url", ""),
                    "has_key": bool(item.get("has_key")),
                    "last4": "",
                }
                for item in rows
            ]
        }

def _register_auth_events(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/auth-events`：登录安全事件（AuditorDep）。"""

    @app.get("/api/admin/auth-events")
    async def auth_events(
        admin: AuditorDep,
        user: str = "",
        limit: int = Query(50, ge=1, le=200),
    ) -> dict:
        """返回本租户最近登录/登出/限流事件；后端缺失时返回空列表。"""
        if deps.auth_events is None:
            return {"events": []}
        return {
            "events": deps.auth_events.list_recent(
                username=user.strip(),
                tenant=admin.tenant,
                limit=limit,
            )
        }

def _register_audit(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/audit`：组织审计索引查询（AuditorDep）。"""

    @app.get("/api/admin/audit")
    async def audit(
        admin: AuditorDep,
        user: str = "",
        thread_id: str = "",
        kind: str = "",
        tool: str = "",
        ok: bool | None = None,
        since: str = "",
        until: str = "",
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict:
        """组织成员的审计索引；可信源仍是各租户的哈希链审计文件。"""
        if deps.control_store is None:
            raise HTTPException(status_code=503, detail="控制面数据库不可用")
        # 只允许查询本租户成员；越权用户名直接返回空，不暴露他人记录。
        names = (
            [row["username"] for row in deps.accounts.list(admin.tenant)]
            if deps.accounts is not None
            else [admin.name]
        )
        if user and user not in names:
            return {"records": [], "total": 0, "has_more": False}
        return deps.control_store.list_audit(
            names,
            user=user.strip(),
            thread_id=thread_id.strip(),
            kind=kind.strip(),
            tool=tool.strip(),
            ok=ok,
            since=since.strip(),
            until=until.strip(),
            limit=limit,
            offset=offset,
        )

def _register_health(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/health`：控制面健康摘要（AuditorDep）。"""

    @app.get("/api/admin/health")
    async def health(admin: AuditorDep) -> dict:
        """管理端健康摘要：数据库连通性 + 进程内计数/连接数。"""
        database_ok = bool(
            deps.control_store is not None and deps.control_store.ping()
        )
        metrics = snapshot()
        return {
            "ok": database_ok,
            "time": datetime.now(UTC).isoformat(timespec="seconds"),
            "api_version": WEB_API_VERSION,
            "database": {
                "ok": database_ok,
                "error": "" if database_ok else "unavailable",
            },
            "metrics": metrics,
        }

def _register_reindex_search(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `POST /api/admin/search/reindex`：重建搜索索引（AdminDep）。"""

    @app.post("/api/admin/search/reindex")
    async def reindex_search(admin: AdminDep) -> dict:
        """重建组织成员的会话搜索索引（标题/摘要）。

        transcript 正文不在控制面，无法从这里反推；已有的正文索引会保留，
        空正文用 `control_sessions.last_message` 兜底。完整正文在用户下次
        保存轨迹时补齐。
        """
        if deps.control_store is None:
            raise HTTPException(status_code=503, detail="控制面数据库不可用")
        names = (
            [row["username"] for row in deps.accounts.list(admin.tenant)]
            if deps.accounts is not None
            else [admin.name]
        )
        count = await asyncio.to_thread(
            deps.control_store.rebuild_session_search, names
        )
        return {"ok": True, "reindexed": count}

def _register_usage(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/usage`：租户用量报表（AuditorDep）。"""

    @app.get("/api/admin/usage")
    async def usage(
        admin: AuditorDep,
        from_day: str = Query(alias="from"),
        to_day: str = Query(alias="to"),
        user: str = "",
        limit: int = Query(1000, ge=1, le=5000),
        offset: int = Query(0, ge=0),
    ) -> dict:
        """按天/用户汇总 token、成本与运行次数；区间非法或超过一年 422。"""
        if deps.control_store is None:
            raise HTTPException(status_code=503, detail="控制面数据库不可用")
        today = datetime.now(UTC).date()
        start = _day(from_day, today - timedelta(days=6))
        end = _day(to_day, today)
        if start > end:
            raise HTTPException(status_code=422, detail="开始日期晚于结束日期")
        if (end - start).days > 366:
            raise HTTPException(status_code=422, detail="查询区间不能超过一年")
        report = deps.control_store.usage_report(
            admin.tenant,
            start.isoformat(),
            end.isoformat(),
            user=user.strip() or None,
            limit=limit,
            offset=offset,
        )
        report["rows"] = [
            _usage_view(row, deps.currency) for row in report["rows"]
        ]
        report["totals"] = _usage_view(report["totals"], deps.currency)
        report["currency"] = deps.currency.code
        report["usd_to_cny"] = float(deps.currency.usd_to_cny)
        return report

def _register_list_workspaces(
    app: FastAPI, deps: AdminDeps
) -> None:
    """注册 `GET /api/admin/workspaces`：组织内可见工作区（AuditorDep）。"""

    @app.get("/api/admin/workspaces")
    async def list_workspaces(
        admin: AuditorDep,
        q: str = "",
        kind: str = "",
        limit: int = Query(200, ge=1, le=500),
    ) -> dict:
        """组织内可见的工作区；auditor 只拿到元数据，不含宿主路径。"""
        store = _workspace_store(deps)
        rows = await asyncio.to_thread(
            store.list_visible,
            admin.tenant,
            admin.name,
            admin.role,
            limit=limit,
        )
        query = q.strip().lower()
        if query:
            rows = [
                row
                for row in rows
                if query in str(row.get("owner", "")).lower()
                or query in str(row.get("display_name", "")).lower()
                or query in str(row.get("root_path", "")).lower()
                or query in str(row.get("workspace_id", "")).lower()
            ]
        if kind:
            rows = [
                row
                for row in rows
                if str(row.get("kind") or "") == kind
            ]
        return {"workspaces": rows}

def _register_list_workspace_acl(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/workspaces/{workspace_id}/acl`（AdminDep）。"""

    @app.get("/api/admin/workspaces/{workspace_id}/acl")
    async def list_workspace_acl(
        workspace_id: str, admin: AdminDep
    ) -> dict:
        """列出工作区只读共享；跨租户按 404 处理。"""
        _workspace_in_tenant(deps, workspace_id, admin)
        return {
            "workspace_id": workspace_id,
            "grants": _workspace_store(deps).acl_list(
                admin.tenant, workspace_id
            ),
        }

def _register_grant_workspace_acl(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `PUT /api/admin/workspaces/{workspace_id}/acl`（AdminDep）。"""

    @app.put("/api/admin/workspaces/{workspace_id}/acl")
    async def grant_workspace_acl(
        workspace_id: str,
        payload: WorkspaceAclRequest,
        admin: AdminDep,
    ) -> dict:
        """授予同租户用户只读共享；跨租户工作区或被授权人一律 404。"""
        _workspace_in_tenant(deps, workspace_id, admin)
        grantee = payload.grantee.strip()
        target = _accounts(deps).get_by_username(grantee)
        if target is None or target.get("tenant") != admin.tenant:
            raise HTTPException(status_code=404, detail="被授权用户不存在")
        grant = _workspace_store(deps).acl_grant(
            admin.tenant,
            workspace_id,
            grantee,
            granted_by=admin.name,
        )
        return {"ok": True, "grant": grant}

def _register_revoke_workspace_acl(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `DELETE /api/admin/workspaces/{workspace_id}/acl/{grantee}`。"""

    @app.delete("/api/admin/workspaces/{workspace_id}/acl/{grantee}")
    async def revoke_workspace_acl(
        workspace_id: str, grantee: str, admin: AdminDep
    ) -> dict:
        """撤销工作区只读共享；`removed` 表示是否确实删到了授权行。"""
        _workspace_in_tenant(deps, workspace_id, admin)
        removed = _workspace_store(deps).acl_revoke(
            admin.tenant, workspace_id, grantee
        )
        return {"ok": True, "removed": bool(removed)}

def _register_reset_user_mfa(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `POST /api/admin/users/{user_id}/mfa-reset`（AdminDep）。"""

    @app.post("/api/admin/users/{user_id}/mfa-reset")
    async def reset_user_mfa(user_id: str, admin: AdminDep) -> dict:
        """清除目标账号 MFA 并吊销其会话；MFA 后端缺失时 503。

        重置事件写审计，但审计失败不阻断重置。
        """
        if deps.mfa is None:
            raise HTTPException(
                status_code=503, detail="MFA 后端未启用"
            )
        row = deps.accounts.get(user_id) if deps.accounts else None
        if row is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        deps.mfa.reset(user_id)
        if deps.sessions is not None:
            deps.sessions.revoke_user(user_id)
        if deps.auth_events is not None:
            try:
                deps.auth_events.record(
                    row.get("username", ""), "mfa_reset"
                )
            except Exception:  # noqa: BLE001 - 审计失败不阻断重置
                pass
        return {"ok": True}

def _register_pending_approvals(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/approvals`：待审批队列（ApproverDep）。"""

    @app.get("/api/admin/approvals")
    async def pending_approvals(
        admin: ApproverDep,
        limit: int = Query(200, ge=1, le=1000),
    ) -> dict:
        """返回本租户待审批队列；四眼审批未启用时 `enabled=false`。"""
        if deps.approvals is None:
            return {"approvals": [], "enabled": False}
        return {
            "enabled": True,
            "approvals": deps.approvals.pending(
                admin.tenant, limit=limit
            ),
        }

def _register_approval_history(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/approvals/history`：审批历史（ApprovalReadDep）。"""

    @app.get("/api/admin/approvals/history")
    async def approval_history(
        admin: ApprovalReadDep,
        status: str = "",
        user: str = "",
        from_day: str = Query("", alias="from"),
        to_day: str = Query("", alias="to"),
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict:
        """分页查询审批历史；未知状态 422，日期区间非法按无过滤处理。"""
        if status and status not in {
            "pending",
            "approved",
            "denied",
            "expired",
        }:
            raise HTTPException(status_code=422, detail="未知审批状态")
        if deps.approvals is None:
            return {
                "enabled": False,
                "records": [],
                "total": 0,
                "has_more": False,
            }
        data = await asyncio.to_thread(
            deps.approvals.history,
            admin.tenant,
            status=status.strip(),
            requested_by=user.strip(),
            from_ts=_epoch(from_day),
            to_ts=_epoch(to_day, end_of_day=True),
            limit=limit,
            offset=offset,
        )
        data["enabled"] = True
        return data

def _register_approval_stream(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `GET /api/admin/approvals/stream`：审批队列 SSE（ApproverDep）。"""

    @app.get("/api/admin/approvals/stream")
    async def approval_stream(
        request: Request,
        admin: ApproverDep,
    ) -> StreamingResponse:
        """审批队列 SSE：快照变化时推送，避免管理端每 5s 空轮询。

        审批可能由另一个进程写入数据库，所以服务端仍以数据库为准做对比；
        这里只降低前端延迟与无效请求，不改变审批事实源。
        """

        async def events() -> AsyncIterator[str]:
            """每 2 秒对比一次待审批快照，仅变化时推送；异常以事件告知。"""
            if deps.approvals is None:
                yield 'data: {"enabled": false, "approvals": [], "count": 0}\n\n'
                return
            last = ""
            while not await request.is_disconnected():
                try:
                    rows = await asyncio.to_thread(
                        deps.approvals.pending, admin.tenant
                    )
                except Exception as exc:  # noqa: BLE001 - 用事件告知客户端
                    yield (
                        "event: error\n"
                        f"data: {json.dumps({'error': str(exc)[:200]})}\n\n"
                    )
                    await asyncio.sleep(5)
                    continue
                payload = json.dumps(
                    {
                        "enabled": True,
                        "approvals": rows,
                        "count": len(rows),
                    },
                    ensure_ascii=False,
                )
                if payload != last:
                    last = payload
                    yield f"data: {payload}\n\n"
                await asyncio.sleep(2)

        return StreamingResponse(
            with_heartbeat(events(), interval_s=15.0),
            media_type="text/event-stream",
            headers=sse_headers(),
        )

def _register_decide_approval(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `POST /api/admin/approvals/{approval_id}/decide`（ApproverDep）。"""

    @app.post("/api/admin/approvals/{approval_id}/decide")
    async def decide_approval(
        approval_id: str,
        payload: ApprovalDecisionRequest,
        admin: ApproverDep,
    ) -> dict:
        """写入四眼审批决定；自批 409（`approval.self`）、不存在 404。

        审批未启用时 503；决定成功会计量并尽力写审计。
        """
        if deps.approvals is None:
            raise HTTPException(
                status_code=503, detail="四眼审批未启用"
            )
        try:
            row = deps.approvals.decide(
                tenant=admin.tenant,
                approval_id=approval_id,
                approver=admin.name,
                approved=payload.approved,
            )
        except SelfApprovalError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "approval.self",
                    "message": str(exc),
                },
            ) from exc
        if row is None:
            raise HTTPException(status_code=404, detail="审批不存在")
        inc(
            "agent_approvals_total",
            {"decision": "approved" if payload.approved else "denied"},
        )
        if deps.auth_events is not None:
            try:
                deps.auth_events.record(
                    admin.name,
                    "approval_decided",
                )
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "approval": row}

def _register_batch_approvals(app: FastAPI, deps: AdminDeps) -> None:
    """注册 `POST /api/admin/approvals/batch`：批量审批（ApproverDep）。"""

    @app.post("/api/admin/approvals/batch")
    async def batch_approvals(
        payload: BatchApprovalRequest,
        admin: ApproverDep,
    ) -> dict:
        """逐条应用审批决定；自批/不存在计入 `results` 的失败项，不中断整批。"""
        if deps.approvals is None:
            raise HTTPException(status_code=503, detail="四眼审批未启用")
        results: list[dict[str, Any]] = []
        updated = 0
        for approval_id in payload.ids:
            try:
                row = await asyncio.to_thread(
                    deps.approvals.decide,
                    tenant=admin.tenant,
                    approval_id=approval_id,
                    approver=admin.name,
                    approved=payload.approved,
                )
            except SelfApprovalError as exc:
                results.append(
                    {"id": approval_id, "ok": False, "error": str(exc)}
                )
                continue
            if row is None:
                results.append(
                    {
                        "id": approval_id,
                        "ok": False,
                        "error": "审批不存在",
                    }
                )
                continue
            updated += 1
            results.append(
                {
                    "id": approval_id,
                    "ok": True,
                    "status": row.get("status", ""),
                }
            )
        if updated:
            inc(
                "agent_approvals_total",
                {
                    "decision": (
                        "approved" if payload.approved else "denied"
                    )
                },
                updated,
            )
        return {"ok": True, "updated": updated, "results": results}


def register_admin_routes(app: FastAPI, deps: AdminDeps) -> None:
    """把全部 `/api/admin/*` 路由挂到 app；鉴权在各自依赖上强制。"""
    _register_list_users(app, deps)
    _register_create_user(app, deps)
    _register_update_user(app, deps)
    _register_reset_password(app, deps)
    _register_get_quota(app, deps)
    _register_save_quota(app, deps)
    _register_user_providers(app, deps)
    _register_save_provider_key(app, deps)
    _register_delete_provider_key(app, deps)
    _register_deployment_providers(app, deps)
    _register_auth_events(app, deps)
    _register_audit(app, deps)
    _register_health(app, deps)
    _register_reindex_search(app, deps)
    _register_usage(app, deps)
    _register_list_workspaces(app, deps)
    _register_list_workspace_acl(app, deps)
    _register_grant_workspace_acl(app, deps)
    _register_revoke_workspace_acl(app, deps)
    _register_reset_user_mfa(app, deps)
    _register_pending_approvals(app, deps)
    _register_approval_history(app, deps)
    _register_approval_stream(app, deps)
    _register_decide_approval(app, deps)
    _register_batch_approvals(app, deps)
