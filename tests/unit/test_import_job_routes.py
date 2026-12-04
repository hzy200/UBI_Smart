"""A3 导入/上传任务入口、状态与取消路由。"""

from __future__ import annotations

import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ubismart.agent_protocol import AgentContext
from ubismart.config import Settings
from ubismart.servers.agent_server_routes import workspace_import as imports
from ubismart.servers.agent_server_routes.workspace_import import (
    ImportDeps,
    register_import_routes,
)


async def _close(_runtime) -> None:
    """空的运行时关闭回调，供构造 ImportDeps。"""
    return None


def _settings(tmp_path, **kwargs) -> Settings:
    """构造开启工作区注册的 Settings，可附加额外字段。"""
    return Settings(
        _env_file=None,
        workspace_registry=True,
        workspace_mount_roots="/mnt/d",
        workspace_upload_max_bytes=1024,
        agent_data_root=str(tmp_path / "agent"),
        **kwargs,
    )


def _client(
    settings: Settings, *, workspace: str
) -> tuple[TestClient, ImportDeps]:
    """用给定工作区搭建导入路由应用，返回测试客户端与依赖。"""
    context = AgentContext(
        workspace=workspace, workspace_id="w1", user="alice"
    )
    deps = ImportDeps(
        context=lambda _request: context,
        new_runtime=lambda _context: SimpleNamespace(execution=None),
        close_runtime=_close,
        settings=settings,
    )
    app = FastAPI()
    register_import_routes(app, deps)
    return TestClient(app), deps


def _drop(_deps, _job, coro, **_kwargs) -> None:
    """替换任务启动：关闭协程而不真正执行，避免后台跑起来。"""
    coro.close()


def _job(status: str = "queued") -> dict:
    """生成带默认字段的导入任务字典。"""
    return {
        "job_id": "j1",
        "status": status,
        "target": "/mnt/d/ws",
        "_cancel": threading.Event(),
        "progress": 0,
        "files": 0,
        "bytes": 0,
    }


def test_import_start_status_cancel(tmp_path, monkeypatch) -> None:
    """导入任务：启动返回 200，重复启动 409，可查状态、可取消且幂等。"""
    monkeypatch.setattr(imports, "validate_source", lambda *a, **k: "/mnt/d/src")
    monkeypatch.setattr(imports, "_spawn_job", _drop)
    client, deps = _client(_settings(tmp_path), workspace="/mnt/d/ws")

    response = client.post(
        "/v1/workspaces/import",
        json={"source_path": "/mnt/d/src"},
    )
    assert response.status_code == 200
    job_id = response.json()["job_id"]
    assert deps.jobs[job_id]["status"] == "queued"

    # 已有进行中的任务 → 409。
    assert client.post(
        "/v1/workspaces/import",
        json={"source_path": "/mnt/d/src"},
    ).status_code == 409

    status = client.get(f"/v1/workspaces/import/{job_id}")
    assert status.status_code == 200
    cancel = client.delete(f"/v1/workspaces/import/{job_id}")
    assert cancel.status_code == 200
    assert deps.jobs[job_id]["_cancel"].is_set()

    # 终态重复取消原样返回。
    deps.jobs[job_id]["status"] = "active"
    assert client.delete(
        f"/v1/workspaces/import/{job_id}"
    ).status_code == 200
    assert client.get("/v1/workspaces/import/missing").status_code == 404


def test_import_routes_registry_off(tmp_path) -> None:
    """关闭 workspace registry 时，导入/上传相关路由全部不可用（404）。"""
    client, _ = _client(
        Settings(_env_file=None, workspace_registry=False),
        workspace="/mnt/d/ws",
    )
    assert client.post(
        "/v1/workspaces/import", json={"source_path": "/mnt/d/src"}
    ).status_code == 404
    assert client.get("/v1/workspaces/import/x").status_code == 404
    assert client.delete("/v1/workspaces/import/x").status_code == 404
    assert client.get("/v1/workspaces/uploads/x").status_code == 404
    assert client.delete("/v1/workspaces/uploads/x").status_code == 404


def test_upload_start_status_cancel_and_limits(tmp_path, monkeypatch) -> None:
    """上传任务：启停查可用，超限返回 413 且不留任务，进行中再传返回 409。"""
    monkeypatch.setattr(imports, "_spawn_job", _drop)
    client, deps = _client(_settings(tmp_path), workspace=str(tmp_path / "ws"))

    response = client.post(
        "/v1/workspaces/uploads",
        files={"archive": ("a.zip", b"abc", "application/zip")},
    )
    assert response.status_code == 200, response.text
    job_id = response.json()["job_id"]
    assert deps.jobs[job_id]["status"] == "receiving"
    assert client.get(
        f"/v1/workspaces/uploads/{job_id}"
    ).status_code == 200

    cancel = client.delete(f"/v1/workspaces/uploads/{job_id}")
    assert cancel.status_code == 200
    assert deps.jobs[job_id]["_cancel"].is_set()

    # 超过上传上限 → 413，且不留下任务。
    settings = _settings(tmp_path)
    settings = settings.model_copy(update={"workspace_upload_max_bytes": 2})
    client, deps = _client(settings, workspace=str(tmp_path / "ws2"))
    before = set(deps.jobs)
    response = client.post(
        "/v1/workspaces/uploads",
        files={"archive": ("a.zip", b"abc", "application/zip")},
    )
    assert response.status_code == 413
    assert set(deps.jobs) == before

    # 进行中的任务阻止第二次上传。
    workspace3 = str(tmp_path / "ws3")
    client, deps = _client(_settings(tmp_path), workspace=workspace3)
    deps.jobs["busy"] = {**_job(status="receiving"), "target": workspace3}
    assert client.post(
        "/v1/workspaces/uploads",
        files={"archive": ("a.zip", b"x", "application/zip")},
    ).status_code == 409
