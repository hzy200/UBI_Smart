"""RFC-0001：从 revision 归档做灾难恢复（替换损坏工作区并保留预恢复信息）。"""

from __future__ import annotations

import hashlib
import io
import tarfile
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ubismart.agent_protocol import AgentContext
from ubismart.config import Settings
from ubismart.servers.agent_server_routes import workspace_import as imports
from ubismart.servers.agent_server_routes.workspace_import import (
    ImportDeps,
    register_import_routes,
)


class _Exec:
    """假执行后端：revision 探针返回固定 commit，其余调用一律成功。"""

    def host_run(self, command: str, *, kind: str, cwd: str):
        """revision 探针返回固定 commit，其余命令一律成功。"""
        if kind == "workspace_revision_probe":
            return SimpleNamespace(ok=True, stdout="deadbeef\n", stderr="")
        return SimpleNamespace(ok=True, stdout="", stderr="")


class _Runtime:
    """持有假执行后端的运行时桩。"""

    execution = _Exec()


async def _noop(_runtime) -> None:
    """异步空操作回调，用于关闭运行时。"""
    return None


def _settings(tmp_path) -> Settings:
    """构造启用工作区注册与归档根目录的隔离 Settings。"""
    return Settings(
        _env_file=None,
        workspace_registry=True,
        workspace_archive_root=str(tmp_path / "archive"),
        workspace_scan_provider="none",
        agent_data_root=str(tmp_path / "agent"),
    )


def _app(context: AgentContext, settings: Settings) -> TestClient:
    """构建注册了导入/恢复路由、注入上下文与运行时的测试客户端。"""
    app = FastAPI()
    register_import_routes(
        app,
        ImportDeps(
            context=lambda _request: context,
            new_runtime=lambda _context: _Runtime(),
            close_runtime=_noop,
            settings=settings,
        ),
    )
    return TestClient(app)


def _archive(path, entries: dict[str, bytes]) -> None:
    """把给定条目打包成 tar.gz 归档文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def _sha(path) -> str:
    """计算文件内容的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """准备目标工作区、归档 tar 与 AgentContext；路径守卫里含 `outside` 的会被拒。"""
    monkeypatch.setattr(
        imports, "_archive_root", lambda _s: str(tmp_path / "archive")
    )
    monkeypatch.setattr(
        imports, "normalize_root", lambda value: str(value)
    )

    def inside(path, root):
        """模拟路径守卫：含 outside 的路径抛错，否则原样返回。"""
        if "outside" in str(path):
            raise imports.PathGuardError("outside")
        return str(path)

    monkeypatch.setattr(imports, "ensure_inside", inside)
    target = tmp_path / "ws"
    target.mkdir()
    (target / "old.txt").write_text("old", encoding="utf-8")
    source = tmp_path / "archive" / "wid" / "rev.tar.gz"
    _archive(
        source,
        {
            ".git/config": b"[core]",
            "README.md": b"restored",
        },
    )
    context = AgentContext(
        workspace=str(target), workspace_id="wid", user="alice"
    )
    return target, source, context, _settings(tmp_path)


def _restore(
    client: TestClient, source, **overrides
) -> object:
    """以默认恢复载荷（可由 overrides 覆盖）POST 到恢复接口。"""
    payload = {
        "revision_id": "rev",
        "archive_path": str(source),
        "archive_sha256": _sha(source),
        "git_commit": "deadbeef",
    }
    payload.update(overrides)
    return client.post("/v1/workspaces/restore", json=payload)


def test_restore_replaces_broken_workspace(env) -> None:
    """恢复用归档内容覆盖目标：旧文件删除、新文件落地、含 .git，返回 active。"""
    target, source, context, settings = env
    response = _restore(_app(context, settings), source)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "active"
    assert (target / "README.md").read_text(encoding="utf-8") == "restored"
    assert not (target / "old.txt").exists()
    assert (target / ".git" / "config").exists()
    assert payload["pre_restore"]["archive_path"]


def test_restore_rejects_sha_mismatch(env) -> None:
    """归档哈希与请求不符时返回 400，不执行解包。"""
    _target, source, context, settings = env
    response = _restore(
        _app(context, settings), source, archive_sha256="bad"
    )
    assert response.status_code == 400


def test_restore_rejects_outside_archive(env) -> None:
    """归档路径落在允许根之外时返回 400，防止读取任意文件。"""
    _target, source, context, settings = env
    response = _restore(
        _app(context, settings), source, archive_path="outside.tar.gz"
    )
    assert response.status_code == 400


def test_restore_rejects_missing_archive(env) -> None:
    """归档文件不存在时返回 400。"""
    _target, source, context, settings = env
    missing = source.parent / "missing.tar.gz"
    response = _restore(
        _app(context, settings), source, archive_path=str(missing)
    )
    assert response.status_code == 400
