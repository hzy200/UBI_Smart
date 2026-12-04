"""恢复中心、记忆与审计查询路由。

所有端点都要求 `UserDep`（CSRF/来源校验由认证依赖强制）；写操作（记忆、
释放租约、维护清理）另有 `rate_limit`。

- `/api/recovery` 汇总需要用户处理的会话：运行中、暂停、待审批、异常中断。
- `/api/memory` 读写项目/会话长期记忆；参数越界 422。
- `/api/ops/*` 释放运行租约、清理过期租约与幂等键（崩溃恢复用）。
- `/api/audit` 查询审计；可信源是租户本地哈希链，这里顺带写控制面索引
  （索引失败不影响查询）。

配置了 Agent 客户端时上述查询代理给 A3；否则本地创建 runtime 并关闭。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from ubismart.audit import read_records_many
from ubismart.identity.tenancy import WebTenant
from ubismart.memory.sessions import SessionIndex
from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import UserDep
from ubismart.web.validation import check_thread_id

_LOG = logging.getLogger(__name__)


class MemoryRequest(BaseModel):
    """记忆写操作请求。

    `action` 决定 remember/forget/clear/pin/priority；`thread_id` 为空表示
    项目级记忆；`text` 有长度上限，避免把超长内容写进记忆文件。
    """

    action: Literal["remember", "forget", "clear", "pin", "priority"]
    thread_id: str = ""
    text: str = Field(default="", max_length=4_000)
    index: int = -1
    scope: str = "project"
    pinned: bool = True
    priority: int = 0


@dataclass(frozen=True)
class OpsDeps:
    """恢复/记忆/审计路由注入依赖；可选后端为 `None` 表示未启用。"""

    tenant: Callable[[AuthUser], WebTenant]
    sweep_expired: Callable[[], Awaitable[None]]
    load_configs: Callable[[AuthUser, WebTenant], None]
    config_for: Callable[..., Any]
    deleted_sessions: set[tuple[str, str]]
    agent_client: Any
    agent_json: Callable[..., Awaitable[dict[str, Any]]]
    ops_runtime: Callable[[WebTenant, Any], Any]
    rate_limit: Callable[[AuthUser], None]
    get_entry: Callable[[str, str], Any]
    control_store: Any
    run_leases: Any | None = None
    idempotency: Any | None = None


def _recovery_via_agent(
    deps: OpsDeps, user: AuthUser, tenant: WebTenant, data: dict
) -> list[dict[str, Any]]:
    """把 A3 返回的恢复项补上本地标题/工作区，并跳过已删除会话。"""
    rows = []
    for item in data.get("items", []):
        thread = str(item.get("thread_id") or "")
        if not thread:
            continue
        if (user.name, thread) in deps.deleted_sessions:
            # 删除是 tombstone：列表不再展示，但审计/检查点仍保留。
            continue
        config = deps.config_for(
            user, tenant, thread, create=False
        )
        rows.append(
            {
                **item,
                "title": (
                    (config.title if config else "")
                    or item.get("title", "")
                ),
                "workspace": (
                    config.workspace
                    if config
                    else item.get("workspace", "")
                ),
            }
        )
    return rows


async def _recovery_entry_status(
    deps: OpsDeps, entry: Any, internal: str
) -> tuple[str, int]:
    """从已驻留 runtime 读取状态：运行中/暂停/待审批。

    返回 `(status, approvals)`；`status` 为空表示该会话无需处理。
    """
    if getattr(entry.runtime, "_stream_active", False):
        return "running", 0
    if entry.runtime.is_paused(internal):
        return "paused", 0
    try:
        approvals = len(
            await entry.runtime.pending_approvals(internal)
        )
    except Exception:  # noqa: BLE001
        approvals = 0
    return ("approval" if approvals else ""), approvals


async def _recovery_interrupted_status(
    deps: OpsDeps,
    tenant: WebTenant,
    config: Any,
    internal: str,
) -> tuple[str, int]:
    """探测异常中断会话是否已暂停或仍有审批；探测失败按中断处理。"""
    runtime = deps.ops_runtime(tenant, config)
    try:
        if runtime.is_paused(internal):
            return "paused", 0
        approvals = len(
            await runtime.pending_approvals(internal)
        )
        if approvals:
            return "approval", approvals
    except Exception:  # noqa: BLE001 - 探测失败仍按中断展示
        return "interrupted", 0
    else:
        return "interrupted", 0
    finally:
        await runtime.aclose()


async def _recovery_local(
    deps: OpsDeps, user: AuthUser, tenant: WebTenant
) -> list[dict[str, Any]]:
    """本地枚举会话索引，挑出需要处理的会话。

    只为至多 10 个中断会话创建 runtime 探测，避免一次列表拉起过多 runtime；
    已有驻留 runtime 的会话直接读内存状态。
    """
    found = SessionIndex(
        tenant.settings.resolved_audit_dir
    ).list(limit=50)
    rows: list[dict[str, Any]] = []
    checked = 0
    for info in found:
        public_thread = tenant.public_thread(info.thread_id)
        if (user.name, public_thread) in deps.deleted_sessions:
            # 删除是 tombstone：列表不再展示，但审计/检查点仍保留。
            continue
        config = deps.config_for(
            user, tenant, public_thread, create=False
        )
        entry = deps.get_entry(user.name, public_thread)
        internal = tenant.thread_id(public_thread)
        if entry is not None:
            status, approvals = await _recovery_entry_status(
                deps, entry, internal
            )
        elif info.interrupted and checked < 10:
            # 每次探测都会新建并关闭 runtime，限制次数以控成本。
            checked += 1
            status, approvals = await _recovery_interrupted_status(
                deps, tenant, config, internal
            )
        else:
            status, approvals = "", 0
        if not status:
            continue
        rows.append(
            {
                "thread_id": public_thread,
                "title": (
                    (config.title if config else "")
                    or info.title
                    or public_thread
                ),
                "workspace": (
                    config.workspace if config else info.workspace
                ),
                "last_active": info.last_seen,
                "status": status,
                "approvals": approvals,
            }
        )
    return rows


def _register_recovery(app: FastAPI, deps: OpsDeps) -> None:
    """注册 `GET /api/recovery`：需要用户处理的会话（UserDep）。"""

    @app.get("/api/recovery")
    async def recovery(user: UserDep) -> dict:
        """列出需要用户处理的会话：待审批、暂停、异常中断或仍在运行。

        先清理过期租约并加载配置；有 Agent 客户端时走 A3，否则本地探测。
        """
        await deps.sweep_expired()
        tenant = deps.tenant(user)
        await asyncio.to_thread(deps.load_configs, user, tenant)
        if deps.agent_client is not None:
            data = await deps.agent_json(
                user, tenant, None, "GET", "/v1/recovery"
            )
            return {"items": _recovery_via_agent(deps, user, tenant, data)}
        return {"items": await _recovery_local(deps, user, tenant)}


def _register_memory(app: FastAPI, deps: OpsDeps) -> None:
    """注册 `GET /api/memory`：读取长期记忆（UserDep）。"""

    @app.get("/api/memory")
    async def memory(
        user: UserDep,
        scope: str = "project",
    ) -> dict:
        """返回指定 scope 的记忆事实；本地分支新建并关闭 runtime。"""
        tenant = deps.tenant(user)
        if deps.agent_client is not None:
            return await deps.agent_json(
                user, tenant, None, "GET", "/v1/memory",
                params={"scope": scope},
            )
        runtime = deps.ops_runtime(tenant, None)
        try:
            facts = runtime.memories(scope=scope)
        finally:
            await runtime.aclose()
        return {"facts": facts}

def _register_memory_write(app: FastAPI, deps: OpsDeps) -> None:
    """注册 `POST /api/memory`：写记忆（UserDep + 限流）。"""

    @app.post("/api/memory")
    async def memory_write(
        request: MemoryRequest,
        user: UserDep,
    ) -> dict:
        """按 `action` 增删/固定/调整记忆；索引或参数越界 422。

        `thread_id` 先换算成带租户前缀的内部 id；写入失败仍会关闭 runtime。
        """
        deps.rate_limit(user)
        tenant = deps.tenant(user)
        if deps.agent_client is not None:
            return await deps.agent_json(
                user, tenant, None, "POST", "/v1/memory",
                json_body=request.model_dump(),
            )
        runtime = deps.ops_runtime(tenant, None)
        internal = (
            tenant.thread_id(request.thread_id)
            if request.thread_id
            else ""
        )
        try:
            if request.action == "remember":
                facts = runtime.remember(
                    request.text,
                    thread_id=internal,
                    scope=request.scope,
                )
            elif request.action == "forget":
                facts = runtime.forget(
                    request.index,
                    thread_id=internal,
                    scope=request.scope,
                )
            elif request.action == "clear":
                facts = runtime.clear_memory(
                    thread_id=internal, scope=request.scope
                )
            elif request.action == "pin":
                facts = runtime.pin_memory(
                    request.index,
                    pinned=request.pinned,
                    thread_id=internal,
                    scope=request.scope,
                )
            else:
                facts = runtime.set_memory_priority(
                    request.index,
                    request.priority,
                    thread_id=internal,
                    scope=request.scope,
                )
        except (IndexError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            await runtime.aclose()
        return {"facts": facts}

def _register_release_lease(app: FastAPI, deps: OpsDeps) -> None:
    """注册 `POST /api/ops/leases/{thread_id}/release`（UserDep + 限流）。"""

    @app.post("/api/ops/leases/{thread_id}/release")
    async def release_lease(thread_id: str, user: UserDep) -> dict:
        """强制释放当前用户某个会话的运行租约（崩溃恢复用）。

        租约键带用户前缀，只能释放自己的会话；租约未启用 404。
        """
        deps.rate_limit(user)
        if deps.run_leases is None:
            raise HTTPException(
                status_code=404, detail="运行租约未启用"
            )
        public_thread = check_thread_id(thread_id)
        released = deps.run_leases.force_release(
            f"{user.name}:{public_thread}"
        )
        return {"released": bool(released)}

def _register_purge_maintenance(
    app: FastAPI, deps: OpsDeps
) -> None:
    """注册 `POST /api/ops/maintenance/purge`：清理过期状态（UserDep + 限流）。"""

    @app.post("/api/ops/maintenance/purge")
    async def purge_maintenance(user: UserDep) -> dict:
        """清理过期租约与幂等键；各后端未启用时对应计数为 0。"""
        deps.rate_limit(user)
        leases = (
            deps.run_leases.purge_expired()
            if deps.run_leases is not None
            else 0
        )
        keys = (
            deps.idempotency.purge_expired()
            if deps.idempotency is not None
            else 0
        )
        return {"leases": int(leases), "idempotency": int(keys)}

def _register_audit(app: FastAPI, deps: OpsDeps) -> None:
    """注册 `GET /api/audit`：查询审计记录（UserDep）。"""

    @app.get("/api/audit")
    async def audit(
        user: UserDep,
        thread_id: str = "",
        limit: int = 100,
    ) -> dict:
        """返回当前租户的审计记录；`thread_id` 经校验后按内部 id 过滤。

        代理 A3 时顺带写控制面索引，索引失败只记 warning，不影响查询。
        """
        tenant = deps.tenant(user)
        if deps.agent_client is not None:
            data = await deps.agent_json(
                user, tenant, None, "GET", "/v1/audit",
                params={
                    "thread_id": (
                        check_thread_id(thread_id) if thread_id else ""
                    ),
                    "limit": max(1, limit),
                },
            )
            if deps.control_store is not None:
                try:
                    await asyncio.to_thread(
                        deps.control_store.index_audit,
                        user.name,
                        list(data.get("records", [])),
                    )
                except Exception:  # noqa: BLE001 - 索引失败不影响查询
                    _LOG.warning("审计索引写入失败", exc_info=True)
            return data
        runtime = deps.ops_runtime(tenant, None)
        try:
            internal = (
                tenant.thread_id(check_thread_id(thread_id))
                if thread_id
                else None
            )
            records = read_records_many(
                runtime.audit_files(),
                thread_id=internal,
                limit=max(1, limit),
            )
        finally:
            await runtime.aclose()
        return {
            "records": [
                record.model_dump(mode="json") for record in records
            ]
        }


def register_ops_routes(app: FastAPI, deps: OpsDeps) -> None:
    """把恢复/记忆/审计/维护端点挂到 app。"""
    _register_recovery(app, deps)
    _register_memory(app, deps)
    _register_memory_write(app, deps)
    _register_release_lease(app, deps)
    _register_purge_maintenance(app, deps)
    _register_audit(app, deps)
