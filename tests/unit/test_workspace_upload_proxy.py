"""RFC-0001：A2 上传/回滚代理与 revision 记录。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from ubismart.config import Settings
from ubismart.control.schema import Base
from ubismart.control.workspaces import WorkspacePolicy, WorkspaceStore
from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import current_user
from ubismart.web.routes.workspaces import (
    WorkspaceRegistryDeps,
    register_workspace_registry_routes,
)


class _Agent:
    """A3 代理存根：记录上传/回滚/删除/恢复载荷并返回固定 revision。"""
    def __init__(self) -> None:
        """初始化任务状态与各类代理调用记录。"""
        self.status = "active"
        self.upload_started: tuple | None = None
        self.rollback_payload: dict | None = None
        self.deleted: list[str] = []
        self.cancelled: list[str] = []
        self.restored: list[dict] = []

    async def workspace_upload_start(
        self, context, *, file_path, filename, **kwargs
    ):
        """读取临时文件内容并记录上传载荷。"""
        data = Path(file_path).read_bytes()
        self.upload_started = (
            context,
            {
                "filename": filename,
                "file_path": file_path,
                "data": data,
                **kwargs,
            },
        )
        return {
            "job_id": "u1",
            "workspace_id": context.workspace_id,
            "status": "receiving",
        }

    async def workspace_upload_status(self, context, job_id):
        """返回固定任务状态与 revision 信息。"""
        return {
            "job_id": job_id,
            "workspace_id": context.workspace_id,
            "status": self.status,
            "bytes": 5,
            "files": 1,
            "scan_status": "clean",
            "revision": {
                "revision_id": "r1",
                "git_commit": "abc1234",
                "archive_path": "/srv/archive/w/r1.tar.gz",
                "archive_sha256": "sha",
                "bytes": 6,
                "files": 2,
            },
        }

    async def workspace_upload_cancel(self, context, job_id):
        """记录取消的 job 并返回 cancelled。"""
        self.cancelled.append(job_id)
        return {
            "job_id": job_id,
            "workspace_id": context.workspace_id,
            "status": "cancelled",
        }

    async def workspace_rollback(self, context, **kwargs):
        """记录回滚载荷并返回回滚前 revision。"""
        self.rollback_payload = kwargs
        return {
            "status": "active",
            "pre_rollback": {
                "revision_id": "pre1",
                "git_commit": "def5678",
                "archive_path": "/srv/archive/w/pre1.tar.gz",
                "archive_sha256": "sha2",
                "bytes": 6,
                "files": 2,
            },
            "bytes": 7,
            "files": 2,
        }

    async def workspace_archive_delete(self, context, archive_path):
        """记录被删除的归档路径。"""
        self.deleted.append(archive_path)
        return {"ok": True}

    async def workspace_restore(self, context, **kwargs):
        """记录恢复载荷并返回恢复前 revision。"""
        self.restored.append(kwargs)
        return {
            "status": "active",
            "pre_restore": {
                "revision_id": "pre-restore",
                "git_commit": "def5678",
                "archive_path": "/srv/archive/w/pre-restore.tar.gz",
                "archive_sha256": "sha",
                "bytes": 8,
                "files": 2,
            },
            "bytes": 9,
            "files": 2,
        }


def _store(tmp_path) -> WorkspaceStore:
    """构造临时 SQLite 版 WorkspaceStore。"""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'control.db'}", future=True
    )
    Base.metadata.create_all(engine)
    return WorkspaceStore(engine, WorkspacePolicy(root="/srv/ws"))


def _app(
    store: WorkspaceStore,
    *,
    agent: _Agent | None = None,
    upload_max: int = 1000,
) -> TestClient:
    """注册工作区路由并覆盖当前用户，返回测试客户端。"""
    app = FastAPI()
    register_workspace_registry_routes(
        app,
        WorkspaceRegistryDeps(
            rate_limit=lambda _user: None,
            store=store,
            enabled=True,
            settings=Settings(
                _env_file=None,
                workspace_registry=True,
                workspace_mount_roots="/mnt/d",
                workspace_upload_max_bytes=upload_max,
                workspace_upload_max_files=100,
                workspace_revisions_keep=10,
            ),
            agent_client=agent or _Agent(),
        ),
    )
    app.dependency_overrides[current_user] = lambda: AuthUser(
        name="alice"
    )
    return TestClient(app)


def _workspace(client: TestClient) -> dict:
    """创建一个 upload 来源的工作区并返回响应。"""
    return client.post(
        "/api/workspaces",
        json={"display_name": "Demo", "source": "upload"},
    ).json()


def test_upload_forwards_file(tmp_path) -> None:
    """上传转交给 A3，传递临时文件路径并在请求后清理。"""
    agent = _Agent()
    client = _app(_store(tmp_path), agent=agent)
    row = _workspace(client)
    response = client.post(
        f"/api/workspaces/{row['workspace_id']}/uploads",
        files={"archive": ("proj.zip", b"PK\x03\x04data", "application/zip")},
    )
    assert response.status_code == 200
    assert response.json()["job_id"] == "u1"
    assert agent.upload_started is not None
    _context, kwargs = agent.upload_started
    assert kwargs["filename"] == "proj.zip"
    assert kwargs["data"] == b"PK\x03\x04data"
    # 传给 A3 的是临时文件路径；请求结束后已清理。
    assert kwargs["file_path"]
    assert not Path(kwargs["file_path"]).exists()


def test_upload_size_limit_is_413(tmp_path) -> None:
    """超过上传上限返回 413 且不启动任务。"""
    agent = _Agent()
    client = _app(_store(tmp_path), agent=agent, upload_max=3)
    row = _workspace(client)
    response = client.post(
        f"/api/workspaces/{row['workspace_id']}/uploads",
        files={"archive": ("proj.zip", b"12345", "application/zip")},
    )
    assert response.status_code == 413
    body = response.json()
    detail = body.get("detail", body)
    assert detail["code"] == "upload.archive_too_large"
    assert detail["limit"] == 3
    assert detail["received"] == 5
    assert agent.upload_started is None


def test_active_status_records_revision_and_usage(tmp_path) -> None:
    """任务完成后记录 revision 并更新工作区用量。"""
    agent = _Agent()
    store = _store(tmp_path)
    client = _app(store, agent=agent)
    row = _workspace(client)
    client.post(
        f"/api/workspaces/{row['workspace_id']}/uploads",
        files={"archive": ("proj.zip", b"data", "application/zip")},
    )
    response = client.get(
        f"/api/workspaces/{row['workspace_id']}/uploads/u1"
    )
    assert response.status_code == 200
    revision = store.get_revision("r1")
    assert revision is not None
    assert revision["status"] == "active"
    assert revision["git_commit"] == "abc1234"
    updated = store.get(row["workspace_id"])
    assert updated["status"] == "active"
    assert updated["used_bytes"] == 6
    assert updated["file_count"] == 2


def test_active_workspace_can_upload_again(tmp_path) -> None:
    """已激活工作区允许再次上传且状态保持 active。"""
    agent = _Agent()
    store = _store(tmp_path)
    client = _app(store, agent=agent)
    row = _workspace(client)
    store.set_status(row["workspace_id"], "active")
    response = client.post(
        f"/api/workspaces/{row['workspace_id']}/uploads",
        files={"archive": ("proj.zip", b"data", "application/zip")},
    )
    assert response.status_code == 200
    assert store.get(row["workspace_id"])["status"] == "active"


def test_failed_status_marks_workspace(tmp_path) -> None:
    """任务失败时把工作区标记为 failed。"""
    agent = _Agent()
    agent.status = "failed"
    store = _store(tmp_path)
    client = _app(store, agent=agent)
    row = _workspace(client)
    client.post(
        f"/api/workspaces/{row['workspace_id']}/uploads",
        files={"archive": ("proj.zip", b"data", "application/zip")},
    )
    client.get(f"/api/workspaces/{row['workspace_id']}/uploads/u1")
    assert store.get(row["workspace_id"])["status"] == "failed"


def test_cancel_forwards(tmp_path) -> None:
    """取消转交给 A3 并记录 job_id。"""
    agent = _Agent()
    client = _app(_store(tmp_path), agent=agent)
    row = _workspace(client)
    response = client.delete(
        f"/api/workspaces/{row['workspace_id']}/uploads/u1"
    )
    assert response.status_code == 200
    assert agent.cancelled == ["u1"]


def test_rollback_records_pre_and_activates_target(tmp_path) -> None:
    """回滚记录回滚前 revision 并激活目标 revision。"""
    agent = _Agent()
    store = _store(tmp_path)
    client = _app(store, agent=agent)
    row = _workspace(client)
    target = store.add_revision(
        row["workspace_id"],
        actor="alice",
        git_commit="abc1234",
        archive_path="/srv/archive/w/r1.tar.gz",
    )
    response = client.post(
        f"/api/workspaces/{row['workspace_id']}/rollback",
        json={"revision_id": target["revision_id"]},
    )
    assert response.status_code == 200
    assert agent.rollback_payload == {
        "revision_id": target["revision_id"],
        "git_commit": "abc1234",
    }
    pre = store.get_revision("pre1")
    assert pre is not None
    assert pre["status"] == "superseded"
    assert (
        store.get_revision(target["revision_id"])["status"] == "active"
    )
    assert store.get(row["workspace_id"])["used_bytes"] == 7


def test_restore_from_archive_records_pre_and_activates(tmp_path) -> None:
    """从归档恢复记录 pre 并激活目标 revision。"""
    agent = _Agent()
    store = _store(tmp_path)
    client = _app(store, agent=agent)
    row = _workspace(client)
    store.set_status(row["workspace_id"], "active")
    revision = store.add_revision(
        row["workspace_id"],
        actor="alice",
        git_commit="abc1234",
        archive_path="/srv/archive/w/r1.tar.gz",
        archive_sha256="sha",
    )
    response = client.post(
        f"/api/workspaces/{row['workspace_id']}/revisions/"
        f"{revision['revision_id']}/restore"
    )
    assert response.status_code == 200, response.text
    assert agent.restored[0]["revision_id"] == revision["revision_id"]
    pre = store.get_revision("pre-restore")
    assert pre is not None
    assert pre["source"] == "restore"
    assert pre["status"] == "superseded"
    assert store.get_revision(revision["revision_id"])["status"] == "active"
    assert store.get(row["workspace_id"])["used_bytes"] == 9


def test_restore_requires_archive(tmp_path) -> None:
    """无归档路径的 revision 恢复返回 409。"""
    agent = _Agent()
    store = _store(tmp_path)
    client = _app(store, agent=agent)
    row = _workspace(client)
    revision = store.add_revision(
        row["workspace_id"], actor="alice", git_commit="abc1234"
    )
    response = client.post(
        f"/api/workspaces/{row['workspace_id']}/revisions/"
        f"{revision['revision_id']}/restore"
    )
    assert response.status_code == 409
    assert agent.restored == []


def test_pin_and_prune(tmp_path) -> None:
    """prune 只删超出保留数的 revision，pin 可固定。"""
    agent = _Agent()
    store = _store(tmp_path)
    client = _app(store, agent=agent)
    row = _workspace(client)
    revisions = [
        store.add_revision(
            row["workspace_id"],
            actor="alice",
            archive_path=f"/srv/archive/w/{index}.tar.gz",
        )
        for index in range(11)
    ]
    response = client.post(
        f"/api/workspaces/{row['workspace_id']}/revisions/prune"
    )
    assert response.status_code == 200
    pruned = response.json()["pruned"]
    assert len(pruned) == 1
    assert agent.deleted == ["/srv/archive/w/0.tar.gz"]
    assert store.get_revision(revisions[0]["revision_id"])["status"] == "pruned"

    target = revisions[1]["revision_id"]
    pinned = client.post(
        f"/api/workspaces/{row['workspace_id']}/revisions/{target}/pin",
        json={"pinned": True},
    )
    assert pinned.status_code == 200
    assert pinned.json()["pinned"] is True


def test_upload_job_from_other_workspace_is_404(tmp_path) -> None:
    """查询其他工作区的上传任务返回 404，防越权。"""
    agent = _Agent()
    agent.status = "active"
    client = _app(_store(tmp_path), agent=agent)
    row = _workspace(client)

    async def wrong(context, job_id):
        """返回属于其他工作区的任务，验证越权查询被拒。"""
        return {
            "job_id": job_id,
            "workspace_id": "other",
            "status": "active",
        }

    agent.workspace_upload_status = wrong  # type: ignore[method-assign]
    response = client.get(
        f"/api/workspaces/{row['workspace_id']}/uploads/u1"
    )
    assert response.status_code == 404
