"""前端托管与运行时配置端点。

从 `web/app.py` 拆出：`/config.json`、SPA 入口、Service Worker、manifest
与静态目录挂载。只做职责归类，行为未改动。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ubismart.protocol.sse_stream import SSE_HEARTBEAT_MS
from ubismart.web.version import WEB_API_VERSION


def install_frontend_routes(
    app: FastAPI,
    *,
    serve_frontend: bool,
    frontend_dir: Path,
    static_dir: Path,
    desktop_mode: bool,
    account_store: Any,
    currency: Any,
) -> None:
    """注册前端托管与运行时配置端点。

    `/config.json` 始终注册（前端启动依赖它），其余 SPA 入口、Service Worker、
    manifest 与 `/static` 仅在 `serve_frontend` 时挂载；纯 API 部署可关闭
    静态托管但仍返回配置。

    参数:
        serve_frontend: 是否托管静态前端资源。
        frontend_dir: `index.html` 等前端入口所在目录。
        static_dir: `/static` 挂载点目录。
        desktop_mode: 桌面模式（决定默认 authMode）。
        account_store: 企业账号存储；非空表示启用 Cookie 会话认证。
        currency: 成本展示配置（币种与汇率）。
    """
    app.state.serve_frontend = serve_frontend
    app.state.frontend_dir = str(frontend_dir)
    app.state.static_dir = str(static_dir)

    @app.get("/config.json", include_in_schema=False)
    async def runtime_config() -> JSONResponse:
        """前端运行时配置；公开但只含非敏感传输参数。

        独立部署时由静态站自己提供 config.json；这里的默认值用于桌面
        与同域反代。
        """
        return JSONResponse(
            {
                "schemaVersion": 1,
                "apiBaseUrl": "",
                "apiVersion": WEB_API_VERSION,
                "authMode": (
                    "local-session"
                    if account_store is not None
                    else ("desktop-token" if desktop_mode else "bearer")
                ),
                "auth": {
                    "csrfHeader": "X-CSRF-Token",
                },
                "cost": currency.as_dict(),
                "sse": {
                    "heartbeatMs": SSE_HEARTBEAT_MS,
                    "idleTimeoutMs": SSE_HEARTBEAT_MS * 3,
                    "reconnectBaseMs": 500,
                    "reconnectMaxMs": 30000,
                    "reconnectMaxAttempts": 3,
                },
                "requestIdHeader": "X-Request-ID",
            },
            headers={"Cache-Control": "no-cache"},
        )

    if not serve_frontend:
        return

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        """返回 SPA 入口 HTML。"""
        return (frontend_dir / "index.html").read_text(encoding="utf-8")

    @app.get("/admin", response_class=HTMLResponse)
    @app.get("/admin/", response_class=HTMLResponse)
    async def admin_index() -> str:
        """管理端是独立静态入口；数据仍全部走 /api/admin/*。"""
        page = frontend_dir / "admin" / "index.html"
        if not page.is_file():
            raise HTTPException(status_code=404, detail="管理端未构建")
        return page.read_text(encoding="utf-8")

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker() -> FileResponse:
        """Service Worker 必须从根路径提供，才能控制 `/` 与应用外壳。"""
        return FileResponse(
            frontend_dir / "sw.js",
            media_type="application/javascript",
            headers={
                "Service-Worker-Allowed": "/",
                "Cache-Control": "no-cache",
            },
        )

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest() -> FileResponse:
        """返回 PWA webmanifest 文件。"""
        return FileResponse(
            frontend_dir / "manifest.webmanifest",
            media_type="application/manifest+json",
        )

    app.mount(
        "/static", StaticFiles(directory=static_dir), name="static"
    )
