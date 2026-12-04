"""只读分享链接路由：创建/列出/撤销 + 匿名只读页面。

安全边界：创建时由 transcript 生成**已脱敏、冻结**的快照（去掉 system 与
工具原始输出、替换工作区/绝对路径、脱敏秘密），之后不再跟随会话变化。
服务端只存 token 的哈希，默认 7 天、最长 30 天，可随时撤销；匿名页面只渲染
转义文本，带 `noindex`/`no-store`，不存在/过期/撤销统一 404。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from ubismart.identity.tenancy import WebTenant
from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import UserDep
from ubismart.web.shares import build_share_payload, render_share_html
from ubismart.web.validation import check_thread_id


class ShareRequest(BaseModel):
    """创建分享的请求体；有效期上限 30 天，防止长期泄露面。"""

    expires_in_days: int = Field(default=7, ge=1, le=30)


@dataclass(frozen=True)
class ShareDeps:
    """分享路由依赖。

    `shares` 为 None 表示未启用控制面数据库；`config_and_tenant` 解析会话
    工作区与租户，`load_transcript` 读取待脱敏的轨迹快照。
    """

    shares: Any | None
    config_and_tenant: Callable[[AuthUser, str], tuple[WebTenant, Any]]
    load_transcript: Callable[..., tuple[list[dict[str, Any]], bool]]
    rate_limit: Callable[[AuthUser], None]
    control_store: Any | None = None


_SHARE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow",
    "Referrer-Policy": "no-referrer",
}


def _not_found() -> HTMLResponse:
    """统一的 404 页面；不区分“不存在/过期/撤销”，避免泄露状态。"""
    return HTMLResponse(
        "<!DOCTYPE html><html lang=\"zh-CN\"><head>"
        "<meta charset=\"utf-8\"><meta name=\"robots\" content=\"noindex\">"
        "<title>分享不存在</title>"
        "<link rel=\"stylesheet\" href=\"/static/share.css\"></head><body>"
        "<main class=\"share-shell\"><h1>分享不存在或已过期</h1>"
        "<p>链接可能已被撤销、过期，或从未存在。</p></main></body></html>",
        status_code=404,
        headers=_SHARE_HEADERS,
    )


def _store(deps: ShareDeps):
    """取分享存储；未启用控制面数据库时返回 503。"""
    if deps.shares is None:
        raise HTTPException(
            status_code=503, detail="分享需要控制面数据库"
        )
    return deps.shares


def _register_create_share(app: FastAPI, deps: ShareDeps) -> None:
    """注册创建分享端点（`POST /api/sessions/{thread_id}/shares`）。"""

    @app.post("/api/sessions/{thread_id}/shares")
    async def create_share(
        thread_id: str,
        payload: ShareRequest,
        user: UserDep,
    ) -> dict:
        """生成脱敏冻结快照并返回一次性分享路径 `/share/{token}`。"""
        deps.rate_limit(user)
        store = _store(deps)
        public_thread = check_thread_id(thread_id)
        tenant, config = deps.config_and_tenant(
            user, public_thread
        )
        # 冻结快照需要完整轨迹；limit=None 取全部消息，脱敏随后在
        # build_share_payload 内完成。
        messages, _ = await asyncio.to_thread(
            deps.load_transcript,
            tenant,
            public_thread,
            limit=None,
            control_store=deps.control_store,
            owner=user.name,
        )
        if not messages:
            raise HTTPException(
                status_code=422,
                detail="该会话还没有可分享的对话轨迹",
            )
        title = (
            (config.title if config is not None else "")
            or public_thread
        )
        workspace = config.workspace if config is not None else ""
        # 脱敏与冻结都在这里完成：去掉 system/工具原始输出、替换路径与秘密。
        data = build_share_payload(
            messages, title=title, workspace=workspace
        )
        try:
            record, token = store.create(
                user.name,
                thread_id=public_thread,
                created_by=user.name,
                title=title,
                payload=data,
                expires_in_days=payload.expires_in_days,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "ok": True,
            "share": record,
            "path": f"/share/{token}",
        }

def _register_list_shares(app: FastAPI, deps: ShareDeps) -> None:
    """注册列出分享端点（按会话，仅本人）。"""

    @app.get("/api/sessions/{thread_id}/shares")
    async def list_shares(thread_id: str, user: UserDep) -> dict:
        """列出该会话下当前用户创建的分享（不含 token）。"""
        public_thread = check_thread_id(thread_id)
        if deps.shares is None:
            return {"enabled": False, "shares": []}
        return {
            "enabled": True,
            "shares": deps.shares.list(user.name, public_thread),
        }

def _register_revoke_share(app: FastAPI, deps: ShareDeps) -> None:
    """注册撤销分享端点；撤销后匿名访问立即 404。"""

    @app.delete("/api/shares/{share_id}")
    async def revoke_share(share_id: str, user: UserDep) -> dict:
        """撤销分享；按用户名隔离，只能撤销自己的。"""
        deps.rate_limit(user)
        removed = _store(deps).revoke(user.name, share_id)
        return {"ok": True, "revoked": bool(removed)}

def _register_share_json(app: FastAPI, deps: ShareDeps) -> None:
    """注册匿名 JSON 读取端点；token 是唯一凭证。"""

    @app.get("/api/share/{token}")
    async def share_json(token: str) -> JSONResponse:
        """按 token 解析已冻结快照；未启用/不存在统一返回 404。"""
        if deps.shares is None:
            return JSONResponse(
                {"error": "share.disabled"}, status_code=404,
                headers=_SHARE_HEADERS,
            )
        data = deps.shares.resolve(token)
        if data is None:
            return JSONResponse(
                {"error": "share.not_found"}, status_code=404,
                headers=_SHARE_HEADERS,
            )
        return JSONResponse(data, headers=_SHARE_HEADERS)

def _register_share_page(app: FastAPI, deps: ShareDeps) -> None:
    """注册匿名 HTML 页面；只渲染转义后的纯文本消息。"""

    @app.get("/share/{token}")
    async def share_page(token: str) -> HTMLResponse:
        """按 token 渲染只读页面；不加载脚本、不渲染模型 HTML。"""
        if deps.shares is None:
            return _not_found()
        data = deps.shares.resolve(token)
        if data is None:
            return _not_found()
        body = render_share_html(
            {
                "title": data.get("title", ""),
                "created_at": data.get("created_at", ""),
                "expires_at": data.get("expires_at", ""),
                "messages": (data.get("payload") or {}).get(
                    "messages", []
                ),
            }
        )
        return HTMLResponse(body, headers=_SHARE_HEADERS)


def register_share_routes(app: FastAPI, deps: ShareDeps) -> None:
    """注册全部分享相关路由（创建/列出/撤销 + 匿名 JSON/页面）。"""
    _register_create_share(app, deps)
    _register_list_shares(app, deps)
    _register_revoke_share(app, deps)
    _register_share_json(app, deps)
    _register_share_page(app, deps)
