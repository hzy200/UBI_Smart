"""出站 Webhook 管理路由。

Webhook 在运行事件发生时由 A2 主动回调外部 HTTPS 地址；secret 只在创建
响应里返回一次，用于接收方校验 `X-CodingAgent-Signature: sha256=...`
（HMAC-SHA256）。URL 校验（只允许 https、公网 IP、固定 443）由
`control.webhooks` 的存储层完成，这里是用户可见的 SSRF 防线，路由层只做
边界映射。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from ubismart.control.webhooks import EVENTS, WebhookError
from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import UserDep


class WebhookRequest(BaseModel):
    """创建 Webhook 的请求体；默认只订阅 run_finished。"""

    name: str = Field(default="Webhook", max_length=64)
    url: str = Field(min_length=8, max_length=1024)
    events: list[str] = Field(
        default_factory=lambda: ["run_finished"], max_length=3
    )


@dataclass(frozen=True)
class WebhookDeps:
    """Webhook 路由依赖；`service.store` 为 None 表示未启用控制面数据库。"""

    service: Any | None
    rate_limit: Callable[[AuthUser], None]


def register_webhook_routes(app: FastAPI, deps: WebhookDeps) -> None:
    """注册 `/api/webhooks` 的列出、创建与删除端点。"""

    def _store():
        """取 Webhook 存储；未配置控制面数据库时返回 503。"""
        if deps.service is None or deps.service.store is None:
            raise HTTPException(
                status_code=503,
                detail="Webhook 需要控制面数据库",
            )
        return deps.service.store

    @app.get("/api/webhooks")
    async def list_webhooks(user: UserDep) -> dict:
        """列出当前用户的 Webhook（不含签名 secret）。"""
        if deps.service is None or deps.service.store is None:
            return {"enabled": False, "webhooks": [], "events": list(EVENTS)}
        return {
            "enabled": True,
            "webhooks": deps.service.store.list(user.name),
            "events": list(EVENTS),
        }

    @app.post("/api/webhooks")
    async def create_webhook(
        payload: WebhookRequest, user: UserDep
    ) -> dict:
        """创建 Webhook 并返回一次性 secret；URL 非法或过不了 SSRF 校验返回 422。

        `WebhookError` 覆盖 https/公网 IP/端口等校验失败，统一映射成 422，
        不把内部校验细节伪装成 500。
        """
        deps.rate_limit(user)
        store = _store()
        try:
            record, secret = store.create(
                user.name,
                url=payload.url,
                events=payload.events,
                name=payload.name,
            )
        except WebhookError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "webhook": record, "secret": secret}

    @app.delete("/api/webhooks/{webhook_id}")
    async def delete_webhook(
        webhook_id: str, user: UserDep
    ) -> dict:
        """删除指定 Webhook；按用户名隔离，只能删自己的。"""
        deps.rate_limit(user)
        removed = _store().delete(user.name, webhook_id)
        return {"ok": True, "removed": bool(removed)}
