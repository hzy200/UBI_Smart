"""桌面壳：本地 HTTP 服务只允许带随机 token 的 loopback 访问。"""

from __future__ import annotations

import httpx
import pytest

from ubismart.config import Settings
from ubismart.desktop.bootstrap import start_server


@pytest.fixture
def settings(tmp_path) -> Settings:
    """桌面模式的最小配置：内存 checkpoint、本地审计目录。"""
    return Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
    )


def _client(server) -> httpx.Client:
    """用服务端端口和 token 构造带鉴权的测试 HTTP 客户端。"""
    return httpx.Client(
        base_url=f"http://127.0.0.1:{server.port}",
        headers={"Authorization": f"Bearer {server.token}"},
        timeout=5.0,
    )


def test_desktop_server_requires_token(settings) -> None:
    """健康检查匿名可访问，业务接口必须携带随机 token；桌面默认只读。"""
    server = start_server(settings, acquire_lock=False)
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{server.port}", timeout=5.0
        ) as anonymous:
            assert anonymous.get("/healthz").status_code == 200
            assert anonymous.get("/api/capabilities").status_code == 401

        with _client(server) as client:
            response = client.get("/api/capabilities")
            assert response.status_code == 200
            data = response.json()
            assert data["read_only"] is True
            assert data["multi_user"] is False
            assert data["server_write_enabled"] is False
    finally:
        server.stop()


def test_desktop_server_is_single_instance(settings) -> None:
    """重复启动第二个实例会被单实例锁拒绝。"""
    first = start_server(settings)
    try:
        with pytest.raises(RuntimeError):
            start_server(settings)
    finally:
        first.stop()


def test_desktop_cancel_all_endpoint_is_desktop_only(settings) -> None:
    """`cancel_all` 只暴露给桌面模式，空状态返回 0。"""
    server = start_server(settings, acquire_lock=False)
    try:
        with _client(server) as client:
            response = client.post("/api/desktop/cancel_all")
            assert response.status_code == 200
            assert response.json()["cancelled"] == 0
    finally:
        server.stop()


def test_desktop_default_is_read_only_but_write_modes_need_server_flag(
    settings,
) -> None:
    """桌面默认只读；写模式会话需要服务端写开关，否则返回 403。"""
    server = start_server(settings, acquire_lock=False)
    try:
        with _client(server) as client:
            denied = client.post(
                "/api/sessions",
                json={
                    "workspace": "/tmp/ws",
                    "access_mode": "write_auto",
                },
            )
            assert denied.status_code == 403
            ok = client.post(
                "/api/sessions",
                json={
                    "workspace": "/tmp/ws",
                    "access_mode": "read_only",
                },
            )
            assert ok.status_code == 200
            assert ok.json()["access_mode"] == "read_only"
    finally:
        server.stop()
