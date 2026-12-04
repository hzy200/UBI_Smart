"""桌面壳生命周期路由：优雅退出与关闭前取消所有运行。

两个端点都要求 `UserDep`（桌面随机 token 认证），且仅在 `desktop_mode` 下
可用：浏览器模式一律 403 `desktop.unavailable`。这是服务端二次判定，
不依赖前端隐藏按钮；桌面桥调用方 origin 另由 `desktop/api.py` 校验。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException

from ubismart.web.dependencies import UserDep


@dataclass(frozen=True)
class DesktopDeps:
    """桌面生命周期路由注入依赖。

    `registry_lock` 保护 `runtimes`/`tenants` 的读取；`desktop_mode` 为假时
    端点返回 403。
    """

    app: FastAPI
    desktop_mode: bool
    registry_lock: Any
    runtimes: Any
    tenants: Any


def register_desktop_routes(app: FastAPI, deps: DesktopDeps) -> None:
    """注册桌面专属端点（关闭与取消全部运行）。"""

    @app.post("/api/desktop/shutdown")
    async def desktop_shutdown(user: UserDep) -> dict:
        """桌面 server 的优雅退出入口；仅 desktop_mode 暴露。

        通过 `call_soon` 把停机排到事件循环下一拍，先让本次响应写回，
        避免关闭瞬间掐断连接。无停机回调时仍返回成功（幂等）。
        """
        if not deps.desktop_mode:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "desktop.unavailable",
                    "message": "桌面专属能力未启用",
                },
            )
        callback = getattr(deps.app.state, "shutdown", None)
        if callable(callback):
            asyncio.get_running_loop().call_soon(callback)
        return {"ok": True}

    @app.post("/api/desktop/cancel_all")
    async def desktop_cancel_all(user: UserDep) -> dict:
        """桌面窗口关闭前协作式取消所有运行；仅桌面模式暴露。

        逐个 runtime 投递 `cancel`，单会话失败不阻断其余；随后最多等待 5 秒
        让在飞 run 退出，超时也返回（`waited=false`）由关闭流程强制处理。
        """
        if not deps.desktop_mode:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "desktop.unavailable",
                    "message": "桌面专属能力未启用",
                },
            )
        # 持锁只做快照；取消动作在锁外进行，避免长耗时阻塞其他请求。
        with deps.registry_lock:
            entries = list(deps.runtimes.items())
        cancelled = 0
        for (owner, public_thread), entry in entries:
            try:
                tenant = deps.tenants.for_user(owner)
                entry.runtime.steer(
                    tenant.thread_id(public_thread),
                    "cancel",
                    source="desktop-close",
                )
                cancelled += 1
            except Exception:  # noqa: BLE001 - 单个会话取消失败不阻断关窗
                continue
        deadline = time.monotonic() + 5.0
        active = False
        while time.monotonic() < deadline:
            with deps.registry_lock:
                active = any(
                    getattr(item.runtime, "_stream_active", False)
                    for item in deps.runtimes.values()
                )
            if not active:
                break
            await asyncio.sleep(0.1)
        return {"cancelled": cancelled, "waited": not active}
