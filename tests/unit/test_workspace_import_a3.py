"""RFC-0001：A3 导入任务的校验与纯函数。"""

from __future__ import annotations

import asyncio
import tempfile
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ubismart.agent_protocol import AgentContext
from ubismart.config import Settings
from ubismart.servers.agent_server_routes import workspace_import as imports
from ubismart.servers.agent_server_routes.workspace_import import (
    ImportDeps,
    _activate,
    _spawn_job,
    _tree_size,
    register_import_routes,
    tar_command,
    validate_source,
)


def _settings(**kwargs) -> Settings:
    """构造带临时任务目录的导入配置，可覆盖个别字段。"""
    data = {
        "_env_file": None,
        "workspace_registry": True,
        "workspace_mount_roots": "/mnt/d,/mnt/e",
        "agent_data_root": tempfile.mkdtemp(prefix="a3-jobs-"),
    }
    data.update(kwargs)
    return Settings(**data)


def test_validate_source_accepts_allowed_root(monkeypatch) -> None:
    """源路径落在允许的挂载根下时通过校验并原样返回。"""
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    source = validate_source(
        _settings(), "/mnt/d/proj", target="/home/agent/ws/demo"
    )
    assert source == "/mnt/d/proj"


def test_validate_source_rejects_outside_root(monkeypatch) -> None:
    """源路径不在任何允许根下时返回 403。"""
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    with pytest.raises(HTTPException) as exc:
        validate_source(
            _settings(), "/home/secret", target="/home/agent/ws/demo"
        )
    assert exc.value.status_code == 403


def test_validate_source_requires_roots(monkeypatch) -> None:
    """未配置任何挂载根时 fail-closed，返回 400。"""
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    with pytest.raises(HTTPException) as exc:
        validate_source(
            _settings(workspace_mount_roots=""),
            "/mnt/d/proj",
            target="/home/agent/ws/demo",
        )
    assert exc.value.status_code == 400


def test_validate_source_rejects_ancestor(monkeypatch) -> None:
    """目标位于源目录之内（源是祖先目录）会造成自拷贝，返回 400。"""
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    with pytest.raises(HTTPException) as exc:
        validate_source(
            _settings(),
            "/mnt/d/proj",
            target="/mnt/d/proj/sub/demo",
        )
    assert exc.value.status_code == 400


def test_tar_command_quotes_paths() -> None:
    """含空格的路径被单引号包裹，并排除 `.agent`。"""
    command = tar_command("/mnt/d/my proj", "/tmp/stage x")
    assert "--exclude=./.agent" in command
    assert "'/mnt/d/my proj'" in command
    assert "'/tmp/stage x'" in command


def test_tree_size_counts_files(tmp_path) -> None:
    """目录树大小按总字节与文件数统计，用于配额校验。"""
    (tmp_path / "a.txt").write_text("12345", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.txt").write_text("123", encoding="utf-8")
    total, files = _tree_size(str(tmp_path))
    assert total == 8
    assert files == 2


def test_activate_moves_staging(tmp_path) -> None:
    """激活把暂存目录整体移动到目标，原暂存位置不再存在。"""
    staging = tmp_path / "stage"
    target = tmp_path / "target"
    staging.mkdir()
    (staging / "x").write_text("x", encoding="utf-8")
    _activate(str(staging), str(target))
    assert not staging.exists()
    assert (target / "x").read_text(encoding="utf-8") == "x"


def test_activate_rejects_non_empty_target(tmp_path) -> None:
    """目标目录非空时拒绝激活，避免覆盖已有工作区内容。"""
    staging = tmp_path / "stage"
    target = tmp_path / "target"
    staging.mkdir()
    target.mkdir()
    (target / "existing").write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError):
        _activate(str(staging), str(target))


def _app(settings: Settings) -> TestClient:
    """搭建注册了导入路由的应用，返回测试客户端。"""
    app = FastAPI()
    register_import_routes(
        app,
        ImportDeps(
            context=lambda _request: AgentContext(
                workspace="/home/agent/ws/demo", workspace_id="wid"
            ),
            new_runtime=lambda _context: None,
            close_runtime=_noop,
            settings=settings,
        ),
    )
    return TestClient(app)


async def _noop(_runtime) -> None:
    """空的运行时关闭回调。"""
    return None


def test_route_rejects_source_outside_roots(monkeypatch) -> None:
    """HTTP 路由层同样对越界源路径返回 403。"""
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    client = _app(_settings())
    response = client.post(
        "/v1/workspaces/import",
        json={"source_path": "/home/secret"},
    )
    assert response.status_code == 403


def test_route_requires_roots(monkeypatch) -> None:
    """路由层未配置根时返回 400，与纯函数一致。"""
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    client = _app(_settings(workspace_mount_roots=""))
    response = client.post(
        "/v1/workspaces/import",
        json={"source_path": "/mnt/d/proj"},
    )
    assert response.status_code == 400


def test_unknown_job_is_404() -> None:
    """查询/删除不存在的导入任务返回 404。"""
    client = _app(_settings())
    assert (
        client.get("/v1/workspaces/import/missing").status_code == 404
    )
    assert (
        client.delete("/v1/workspaces/import/missing").status_code == 404
    )


def test_registry_off_returns_404(monkeypatch) -> None:
    """工作区注册表关闭时导入端点整体不可用，返回 404。"""
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    client = _app(_settings(workspace_registry=False))
    response = client.post(
        "/v1/workspaces/import",
        json={"source_path": "/mnt/d/proj"},
    )
    assert response.status_code == 404


def _job_deps(tmp_path) -> ImportDeps:
    """构造指向临时任务目录的 ImportDeps，供后台任务用例。"""
    return ImportDeps(
        context=lambda _request: AgentContext(
            workspace="/home/agent/ws/demo", workspace_id="wid"
        ),
        new_runtime=lambda _context: None,
        close_runtime=_noop,
        settings=_settings(agent_data_root=str(tmp_path)),
    )


def test_spawn_job_keeps_reference_and_records_failure(tmp_path) -> None:
    """后台任务持有引用；异常时清除引用并把任务置为 failed。"""
    deps = _job_deps(tmp_path)
    job = {
        "job_id": "job-1",
        "status": "queued",
        "_cancel": threading.Event(),
    }

    async def boom() -> None:
        """后台协程桩：让出一次后抛错，触发失败清理。"""
        await asyncio.sleep(0)
        raise RuntimeError("boom")

    async def scenario() -> None:
        """驱动任务并断言引用记录、异常后清理与 failed 标记。"""
        task = _spawn_job(deps, job, boom())
        assert job["_task"] is task
        with pytest.raises(RuntimeError):
            await task
        await asyncio.sleep(0)
        assert "_task" not in job
        assert job["status"] == "failed"
        assert "boom" in job["error"]

    asyncio.run(scenario())


def test_spawn_job_timeout_marks_failed(tmp_path) -> None:
    """任务超时会被取消并标记 failed，错误信息含超时说明。"""
    deps = _job_deps(tmp_path)
    job = {
        "job_id": "job-2",
        "status": "queued",
        "_cancel": threading.Event(),
    }

    async def slow() -> None:
        """长时间睡眠的协程，用于触发超时取消。"""
        await asyncio.sleep(10)

    async def scenario() -> None:
        """驱动任务并断言超时后 failed 与取消信号。"""
        task = _spawn_job(deps, job, slow(), timeout_s=0.01)
        with pytest.raises(TimeoutError):
            await task
        await asyncio.sleep(0)
        assert job["status"] == "failed"
        assert "超时" in job["error"]
        assert job["_cancel"].is_set()

    asyncio.run(scenario())


class _Exec:
    """可配置成功/失败的假执行面，host_run 返回简单结果对象。"""

    def __init__(self, *, ok: bool = True) -> None:
        """保存执行成败标志。"""
        self.ok = ok

    def host_run(self, command: str, *, kind: str, cwd: str):
        """返回固定成败的简单结果对象。"""
        from types import SimpleNamespace

        return SimpleNamespace(
            ok=self.ok,
            stdout="",
            stderr="" if self.ok else "failed",
        )


class _ImportRuntime:
    """只挂一个可注入 execution 的运行时桩。"""

    def __init__(self, execution) -> None:
        """保存注入的执行面。"""
        self.execution = execution


def _import_deps(tmp_path, execution, close=None):
    """构造带可注入执行面与关闭回调的 ImportDeps。"""
    settings = _settings()
    context = AgentContext(
        workspace=str(tmp_path / "ws"),
        workspace_id="w1",
        user="alice",
    )
    deps = ImportDeps(
        context=lambda _request: context,
        new_runtime=lambda _context: _ImportRuntime(execution),
        close_runtime=close or _noop,
        settings=settings,
    )
    return deps, context


def _import_job(tmp_path) -> dict:
    """生成指向临时源/目标目录的导入任务字典。"""
    return {
        "job_id": "j1",
        "source": str(tmp_path / "src"),
        "target": str(tmp_path / "ws"),
        "_cancel": threading.Event(),
        "status": "queued",
    }


def test_run_import_success_and_cancel(tmp_path, monkeypatch) -> None:
    """正常导入置为 active 并记录 revision；提前取消则置为 cancelled。"""
    from ubismart.servers.agent_server_models import WorkspaceImportBody

    exec_ = _Exec()
    deps, context = _import_deps(tmp_path, exec_)
    monkeypatch.setattr(imports, "_tree_size", lambda _path: (10, 2))
    monkeypatch.setattr(imports, "_attach_git_history", lambda *a: None)
    monkeypatch.setattr(imports, "_activate_replace", lambda *a: None)
    monkeypatch.setattr(imports, "_cleanup", lambda *a: None)
    monkeypatch.setattr(imports, "_remove_file", lambda *a: None)
    monkeypatch.setattr(
        imports,
        "_create_revision",
        lambda *a, **k: {"revision_id": "r1", "archive_path": ""},
    )
    body = WorkspaceImportBody(
        source_path=str(tmp_path / "src"), max_files=10
    )
    job = _import_job(tmp_path)
    asyncio.run(imports._run_import(deps, context, job, body))
    assert job["status"] == "active"
    assert job["revision"]["revision_id"] == "r1"

    job = _import_job(tmp_path)
    job["_cancel"].set()
    asyncio.run(imports._run_import(deps, context, job, body))
    assert job["status"] == "cancelled"


def test_run_import_failure_branches(tmp_path, monkeypatch) -> None:
    """执行面缺失、host_run 失败、超配额等各种失败分支都置为 failed。"""
    from ubismart.servers.agent_server_models import WorkspaceImportBody

    body = WorkspaceImportBody(
        source_path=str(tmp_path / "src"), max_files=10
    )
    monkeypatch.setattr(imports, "_cleanup", lambda *a: None)
    monkeypatch.setattr(imports, "_remove_file", lambda *a: None)
    monkeypatch.setattr(imports, "_attach_git_history", lambda *a: None)
    monkeypatch.setattr(imports, "_activate_replace", lambda *a: None)
    monkeypatch.setattr(
        imports,
        "_create_revision",
        lambda *a, **k: {"revision_id": "r1", "archive_path": ""},
    )

    # 执行面不可用。
    class _NoExec:
        """无 execution 属性的运行时桩，验证执行面缺失分支。"""
        pass

    deps, context = _import_deps(tmp_path, _NoExec())
    job = _import_job(tmp_path)
    asyncio.run(imports._run_import(deps, context, job, body))
    assert job["status"] == "failed"

    # host_run 失败。
    deps, context = _import_deps(tmp_path, _Exec(ok=False))
    job = _import_job(tmp_path)
    asyncio.run(imports._run_import(deps, context, job, body))
    assert job["status"] == "failed"

    # 配额/字节/文件数上限。
    for kwargs in (
        {"quota_bytes": 1},
        {"max_bytes": 1},
        {"max_files": 1},
    ):
        deps, context = _import_deps(tmp_path, _Exec())
        monkeypatch.setattr(imports, "_tree_size", lambda _path: (10, 2))
        job = _import_job(tmp_path)
        limited = WorkspaceImportBody(
            source_path=str(tmp_path / "src"), **kwargs
        )
        asyncio.run(imports._run_import(deps, context, job, limited))
        assert job["status"] == "failed"

    # close_runtime 抛错不影响任务结果。
    async def _boom(_runtime):
        """关闭运行时即抛错的回调，验证不影响任务结果。"""
        raise RuntimeError("close failed")

    deps, context = _import_deps(tmp_path, _Exec(), close=_boom)
    monkeypatch.setattr(imports, "_tree_size", lambda _path: (10, 2))
    job = _import_job(tmp_path)
    asyncio.run(imports._run_import(deps, context, job, body))
    assert job["status"] == "active"
