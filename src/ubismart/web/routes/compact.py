"""上下文压缩并分叉路由。

`POST /api/context/{thread_id}/compact`（`UserDep`，CSRF/来源校验由认证依赖
强制）。压缩生成确定性摘要 + 最近纯文本轮次，创建**新 thread** 并沿用原
workspace/权限/模型；原 thread 原样保留，不原地删消息。

- 运行中的会话拒绝压缩（`reject_active` 抛错），避免与在飞 run 竞争状态。
- 配置了 Agent 客户端时把请求代理给 A3；否则本地 `ops_runtime` 执行并关闭。
- 压缩失败映射为 409；成功返回新 `thread_id` 与来源 `source_thread_id`。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException

from ubismart.identity.tenancy import WebTenant
from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import UserDep
from ubismart.web.models import CompactRequest, SessionConfig
from ubismart.web.validation import check_thread_id


@dataclass(frozen=True)
class CompactDeps:
    """压缩路由注入依赖。

    `config_and_tenant` 解析并校验会话归属；`reject_active` 拒绝运行中会话；
    `ops_runtime` 在本地模式下创建 runtime（调用方负责 `aclose`）。
    """

    config_and_tenant: Callable[[AuthUser, str], tuple[WebTenant, Any]]
    reject_active: Callable[[AuthUser, str], None]
    agent_client: Any
    agent_json: Callable[..., Awaitable[dict[str, Any]]]
    set_config: Callable[[AuthUser, WebTenant, Any], None]
    effective_access: Callable[[Any], str | None]
    ops_runtime: Callable[[WebTenant, Any], Any]


def register_compact_routes(app: FastAPI, deps: CompactDeps) -> None:
    """注册上下文压缩端点。"""

    @app.post("/api/context/{thread_id}/compact")
    async def compact_context(
        thread_id: str,
        request: CompactRequest,
        user: UserDep,
    ) -> dict:
        """压缩并分叉；原 thread 保留，不原地删消息。

        `thread_id` 先经 `check_thread_id` 规范化以防越权/注入；运行中的
        会话被拒绝。新线程配置写入后返回其 public id。
        """
        public_thread = check_thread_id(thread_id)
        deps.reject_active(user, public_thread)
        tenant, config = deps.config_and_tenant(user, public_thread)
        if deps.agent_client is not None:
            result = await deps.agent_json(
                user, tenant, config, "POST",
                f"/v1/compact/{public_thread}",
                json_body={"keep_recent": request.keep_recent},
            )
            target_public = str(result.get("thread_id") or "")
            if target_public:
                deps.set_config(
                    user,
                    tenant,
                    SessionConfig(
                        thread_id=target_public,
                        workspace=(
                            config.workspace
                            if config
                            else tenant.workspace
                        ),
                        workspace_id=config.workspace_id if config else "",
                        access_mode=deps.effective_access(config),
                        model=config.model if config else "",
                        provider=config.provider if config else "",
                    ),
                )
            return {
                "thread_id": target_public,
                "source_thread_id": public_thread,
            }
        runtime = deps.ops_runtime(tenant, config)
        try:
            target_internal = await runtime.compact_thread(
                tenant.thread_id(public_thread),
                keep_recent=request.keep_recent,
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=409,
                detail=f"{type(exc).__name__}: {exc}",
            ) from exc
        finally:
            await runtime.aclose()
        # 对外只暴露去掉租户前缀的 public thread；内部 runtime 用带前缀的 id。
        target_public = tenant.public_thread(target_internal)
        deps.set_config(
            user,
            tenant,
            SessionConfig(
                thread_id=target_public,
                workspace=config.workspace if config else tenant.workspace,
                workspace_id=config.workspace_id if config else "",
                access_mode=deps.effective_access(config),
                model=config.model if config else "",
                provider=config.provider if config else "",
            ),
        )
        return {"thread_id": target_public, "source_thread_id": public_thread}
