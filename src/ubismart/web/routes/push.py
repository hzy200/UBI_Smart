"""Web Push 配置与订阅。

订阅按用户隔离（键为 `user.name`）；endpoint 与设备密钥只在服务端保存，
配置端点只暴露 VAPID 公钥。每个端点都要求 `UserDep`，写操作另有
`rate_limit`。未配置 VAPID 或未安装 `.[webpush]` 时接口降级为
`enabled:false`，不影响站内通知。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, Field

from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import UserDep


class SubscriptionKeys(BaseModel):
    """推送订阅的客户端密钥（浏览器生成的 P-256 公钥与认证秘密）。"""

    p256dh: str = Field(min_length=1, max_length=255)
    auth: str = Field(min_length=1, max_length=128)


class SubscriptionRequest(BaseModel):
    """保存设备推送订阅：`endpoint` 为浏览器推送服务地址。"""

    endpoint: str = Field(min_length=1, max_length=4096)
    keys: SubscriptionKeys
    user_agent: str = Field(default="", max_length=255)


class UnsubscribeRequest(BaseModel):
    """按 endpoint 删除该设备的推送订阅。"""

    endpoint: str = Field(min_length=1, max_length=4096)


@dataclass(frozen=True)
class PushDeps:
    """推送路由注入依赖；`push=None` 表示未配置，端点降级。"""

    push: Any | None
    rate_limit: Callable[[AuthUser], None]


def register_push_routes(app: FastAPI, deps: PushDeps) -> None:
    """注册 Web Push 配置/订阅/退订端点（均需 `UserDep`）。"""

    @app.get("/api/push/config")
    async def push_config(user: UserDep) -> dict:
        """返回前端订阅所需的 VAPID 公钥；未配置时 `enabled=false`。"""
        if deps.push is None:
            return {"enabled": False, "public_key": ""}
        return deps.push.config()

    @app.post("/api/push/subscriptions")
    async def subscribe(
        payload: SubscriptionRequest, user: UserDep
    ) -> dict:
        """保存当前设备的推送订阅；按用户隔离，返回订阅 id。"""
        deps.rate_limit(user)
        if deps.push is None or not deps.push.enabled:
            return {"ok": False, "enabled": False}
        subscription = deps.push.store.add_push_subscription(
            user.name,
            endpoint=payload.endpoint,
            p256dh=payload.keys.p256dh,
            auth=payload.keys.auth,
            user_agent=payload.user_agent,
        )
        return {
            "ok": subscription is not None,
            "enabled": True,
            "id": (subscription or {}).get("id", ""),
        }

    @app.delete("/api/push/subscriptions")
    async def unsubscribe(
        payload: UnsubscribeRequest, user: UserDep
    ) -> dict:
        """删除当前用户的指定 endpoint 订阅；不存在也返回成功。"""
        deps.rate_limit(user)
        if deps.push is None or deps.push.store is None:
            return {"ok": True, "removed": False, "enabled": False}
        removed = deps.push.store.remove_push_subscription(
            user.name, endpoint=payload.endpoint
        )
        return {"ok": True, "removed": bool(removed), "enabled": True}
