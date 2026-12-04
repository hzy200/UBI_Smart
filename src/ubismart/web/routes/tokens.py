"""个人访问令牌（PAT）管理路由。

PAT 以 Bearer 形式调用 `/api/*`，只允许 read/run/audit 三类最小 scope；
明文只在创建响应里返回一次，服务端只存哈希，因此创建后无法再取回。
依赖企业账号与控制面数据库：`deps.tokens` 为空表示未启用，相关写操作返回
503，而不是伪装成成功。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from ubismart.control.api_tokens import SCOPES, normalize_scopes
from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import UserDep


class TokenRequest(BaseModel):
    """创建 PAT 的请求体。

    `scopes` 随后交给 `normalize_scopes` 归一并校验，最多 3 个；默认只给
    `read`，避免默认令牌拿到写/运行权限。
    """

    name: str = Field(default="CI token", max_length=64)
    scopes: list[str] = Field(
        default_factory=lambda: ["read"], max_length=3
    )
    expires_in_days: int = Field(default=90, ge=0, le=3650)


@dataclass(frozen=True)
class TokenDeps:
    """PAT 路由依赖；`tokens` 为 None 表示未启用控制面数据库。"""

    tokens: Any | None
    rate_limit: Callable[[AuthUser], None]


def register_token_routes(app: FastAPI, deps: TokenDeps) -> None:
    """注册 `/api/tokens` 的列出、创建与撤销端点。"""

    def _store():
        """取令牌存储；未配置时返回 503，避免把“未启用”误报成 500。"""
        if deps.tokens is None:
            raise HTTPException(
                status_code=503,
                detail="个人访问令牌需要企业账号与控制面数据库",
            )
        return deps.tokens

    @app.get("/api/tokens")
    async def list_tokens(user: UserDep) -> dict:
        """列出当前用户的 PAT 元数据（不含明文或哈希）。"""
        if deps.tokens is None:
            return {"enabled": False, "tokens": [], "scopes": list(SCOPES)}
        return {
            "enabled": True,
            "tokens": deps.tokens.list(user.name),
            "scopes": list(SCOPES),
        }

    @app.post("/api/tokens")
    async def create_token(
        payload: TokenRequest, user: UserDep
    ) -> dict:
        """创建 PAT 并返回一次性明文；scope 非法或为空返回 422。

        限流先于落库，避免单个账号批量刷出令牌。
        """
        deps.rate_limit(user)
        store = _store()
        try:
            selected = normalize_scopes(payload.scopes)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not selected:
            raise HTTPException(
                status_code=422, detail="至少选择一个 scope"
            )
        record, token = store.create(
            username=user.name,
            user_id=user.user_id,
            name=payload.name,
            scopes=selected,
            expires_in_days=payload.expires_in_days,
        )
        return {"ok": True, "token": token, "record": record}

    @app.delete("/api/tokens/{token_id}")
    async def revoke_token(token_id: str, user: UserDep) -> dict:
        """撤销指定 PAT；按用户名隔离，只能撤销自己的令牌。"""
        deps.rate_limit(user)
        removed = _store().revoke(user.name, token_id)
        return {"ok": True, "revoked": bool(removed)}
