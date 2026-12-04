"""A3 状态与工作区路由：成功、限流、越界与错误映射。

直接注册路由并注入假 deps，绕开 token/上下文头；鉴权与装配由
`test_agent_server.py` / `test_server_entrypoint.py` 负责。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ubismart.agent_protocol import AgentContext
from ubismart.audit import AuditLogger, AuditRecord
from ubismart.audit.logger import now_iso
from ubismart.config import Settings
from ubismart.sandbox.snapshots import RestoreResult, SnapshotEntry
from ubismart.servers.agent_server_routes.state import StateDeps, register_state_routes
from ubismart.servers.agent_server_routes.workspace import (
    WorkspaceDeps,
    register_workspace_routes,
)

pytestmark = pytest.mark.regression


class _Runtime:
    """最小 runtime 替身：可注入失败点、记录调用，供路由层断言成功/错误映射。"""

    def __init__(self) -> None:
        """初始化关闭计数、限额与调用记录等桩状态。"""
        self.closed = 0
        self.limits: list[int] = []
        self.calls: list[tuple] = []
        self.fail = ""
        self.invalid_index = False

    def last_run_started_at(self, thread_id: str | None = None) -> str:
        """返回固定时间戳。"""
        return "2026-01-01T00:00:00+00:00"

    async def checkpoints(self, thread_id: str, *, limit: int = 20):
        """记录 limit，按配置抛错或返回一个检查点。"""
        self.limits.append(limit)
        if self.fail == "checkpoints":
            raise RuntimeError("checkpoint 不可用")
        return [{"checkpoint_id": "c1"}]

    async def fork(self, thread_id: str, *, checkpoint_id: str = "") -> str:
        """按配置抛错或返回 fork 结果。"""
        if self.fail == "fork":
            raise RuntimeError("fork 失败")
        return "forked"

    async def rewind(
        self, thread_id: str, *, checkpoint_id: str = "", steps: int = 1
    ) -> str:
        """记录回退参数，按配置抛错或返回检查点 id。"""
        self.calls.append(("rewind", steps, checkpoint_id))
        if self.fail == "rewind":
            raise RuntimeError("rewind 失败")
        return "cp-1"

    def memories(self, *, scope: str = "project"):
        """返回按作用域构造的记忆条目。"""
        return [f"{scope}:fact"]

    def remember(self, text: str, *, thread_id: str = "", scope: str = "project"):
        """返回写入后的记忆列表。"""
        return [text]

    def forget(self, index: int, *, thread_id: str = "", scope: str = "project"):
        """按配置抛越界异常或返回删除结果。"""
        if self.invalid_index:
            raise IndexError("索引越界")
        return ["forgotten"]

    def clear_memory(self, *, thread_id: str = "", scope: str = "project"):
        """清空并返回空记忆列表。"""
        return []

    def pin_memory(
        self,
        index: int,
        *,
        pinned: bool = True,
        thread_id: str = "",
        scope: str = "project",
    ):
        """返回带固定标志的记忆列表。"""
        return [f"pin:{pinned}"]

    def set_memory_priority(
        self,
        index: int,
        priority: int,
        *,
        thread_id: str = "",
        scope: str = "project",
    ):
        """返回带优先级的记忆列表。"""
        return [f"priority:{priority}"]

    def list_snapshots(self, *, limit: int = 20):
        """按配置抛错或返回一个快照条目。"""
        if self.fail == "snapshots":
            raise RuntimeError("快照不可用")
        return [SnapshotEntry("s1", "a.txt")]

    def diff_snapshot(self, *, path=None, snapshot_id=None) -> str:
        """返回按路径或快照 id 拼出的 diff。"""
        return f"diff:{path or snapshot_id}"

    def restore_since(self, prefix: str, *, dry_run: bool = False):
        """返回按前缀恢复的结果列表。"""
        return [RestoreResult(ok=True, path="a.txt", message=prefix)]

    def restore(self, *, path=None, snapshot_id=None) -> RestoreResult:
        """返回按路径或快照 id 恢复成功的单个结果。"""
        return RestoreResult(ok=True, path=path or "a.txt")

    def store_upload(
        self, filename: str, data: bytes, *, thread_id: str = "", max_bytes: int = 0
    ):
        """返回上传文件的路径、相对路径与字节数。"""
        return {
            "path": f"/ws/.agent/uploads/{thread_id}/{filename}",
            "relative_path": f".agent/uploads/{thread_id}/{filename}",
            "bytes": len(data),
        }

    async def aclose(self) -> None:
        """记录运行时被关闭。"""
        self.closed += 1


def _state_client(tmp_path: Path, runtime: _Runtime) -> TestClient:
    """注册状态路由，上下文用临时目录、运行时用共享的假对象。"""
    app = FastAPI()
    audit_dir = tmp_path / "audit"
    states: dict = {}

    async def close(runtime) -> None:
        """关闭共享的假运行时。"""
        await runtime.aclose()

    register_state_routes(
        app,
        StateDeps(
            context=lambda request: AgentContext(workspace=str(tmp_path)),
            new_runtime=lambda context: runtime,
            close_runtime=close,
            reject_active=lambda context, thread_id: None,
            audit_dir=lambda context: audit_dir,
            states=states,
        ),
    )
    return TestClient(app)


def _workspace_client(
    tmp_path: Path,
    runtime: _Runtime,
    **overrides,
) -> tuple[TestClient, Path]:
    """注册工作区路由并建出真实工作区目录，返回客户端与目录以便造数据。"""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    app = FastAPI()

    async def close(runtime) -> None:
        """关闭共享的假运行时。"""
        await runtime.aclose()

    settings = Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        wsl_workspace=str(workspace),
        **overrides,
    )
    register_workspace_routes(
        app,
        WorkspaceDeps(
            context=lambda request: AgentContext(workspace=str(workspace)),
            new_runtime=lambda context: runtime,
            close_runtime=close,
            reject_active=lambda context, thread_id: None,
            settings=settings,
        ),
    )
    return TestClient(app), workspace


# ---------------- state ----------------

def test_run_started_and_checkpoints(tmp_path) -> None:
    """run_started 返回时间前缀；checkpoints 透传结果，并把 limit=0 规整为 1。"""
    runtime = _Runtime()
    client = _state_client(tmp_path, runtime)

    assert client.get("/v1/run_started/t1").json()["prefix"].startswith("2026")
    response = client.get("/v1/checkpoints/t1?limit=0")
    assert response.status_code == 200
    assert response.json()["checkpoints"] == [{"checkpoint_id": "c1"}]
    assert runtime.limits == [1]


def test_checkpoints_error_maps_to_503(tmp_path) -> None:
    """checkpoint 读取抛异常时映射为 503（服务不可用），而非 500。"""
    runtime = _Runtime()
    runtime.fail = "checkpoints"
    response = _state_client(tmp_path, runtime).get("/v1/checkpoints/t1")
    assert response.status_code == 503


def test_fork_and_rewind(tmp_path) -> None:
    """fork 返回新 thread；rewind 返回目标 checkpoint，且 steps=0 规整为 1。"""
    runtime = _Runtime()
    client = _state_client(tmp_path, runtime)

    assert client.post("/v1/fork/t1").json() == {"thread_id": "forked"}
    assert (
        client.post("/v1/rewind/t1?steps=0&checkpoint_id=cp").json()
        == {"checkpoint_id": "cp-1"}
    )
    assert runtime.calls == [("rewind", 1, "cp")]


def test_fork_and_rewind_errors_map_to_409(tmp_path) -> None:
    """fork/rewind 抛异常时映射为 409（冲突），表示当前会话状态不允许该操作。"""
    runtime = _Runtime()
    client = _state_client(tmp_path, runtime)
    runtime.fail = "fork"
    assert client.post("/v1/fork/t1").status_code == 409
    runtime.fail = "rewind"
    assert client.post("/v1/rewind/t1").status_code == 409


def test_memory_actions(tmp_path) -> None:
    """记忆读取与各动作（remember/forget/clear/pin/priority）走对分支；越界索引 422。"""
    runtime = _Runtime()
    client = _state_client(tmp_path, runtime)

    assert client.get("/v1/memory?scope=project").json() == {
        "facts": ["project:fact"]
    }
    cases = [
        ({"action": "remember", "text": "x"}, ["x"]),
        ({"action": "forget", "index": 0}, ["forgotten"]),
        ({"action": "clear"}, []),
        ({"action": "pin", "index": 0, "pinned": False}, ["pin:False"]),
        ({"action": "priority", "index": 0, "priority": 3}, ["priority:3"]),
    ]
    for body, expected in cases:
        response = client.post("/v1/memory", json=body)
        assert response.status_code == 200, body
        assert response.json()["facts"] == expected

    runtime.invalid_index = True
    assert client.post("/v1/memory", json={"action": "forget"}).status_code == 422


def test_audit_sessions_and_recovery(tmp_path) -> None:
    """审计按 thread 过滤、会话搜索无命中返回空、恢复接口返回 items 结构。"""
    runtime = _Runtime()
    logger = AuditLogger(tmp_path / "audit")
    logger.write(
        AuditRecord(
            ts=now_iso(),
            kind="run_start",
            thread_id="t1",
            detail="hello",
        )
    )
    client = _state_client(tmp_path, runtime)

    records = client.get("/v1/audit?thread_id=t1").json()["records"]
    assert records and records[0]["thread_id"] == "t1"
    assert client.get("/v1/sessions?q=nomatch").json()["sessions"] == []
    assert "items" in client.get("/v1/recovery").json()


# ---------------- workspace ----------------

def test_files_and_file_content(tmp_path) -> None:
    """列出/读取工作区文件生效；越界路径与不存在的文件返回 422。"""
    runtime = _Runtime()
    client, workspace = _workspace_client(tmp_path, runtime)
    (workspace / "a.txt").write_text("hi", encoding="utf-8")

    listing = client.get("/v1/files").json()
    assert any(item["name"] == "a.txt" for item in listing["entries"])
    assert client.get("/v1/file?path=a.txt").json()["content"] == "hi"

    assert client.get("/v1/files?path=../x").status_code == 422
    assert client.get("/v1/file?path=missing.txt").status_code == 422


def test_host_files_route_uses_a2l(tmp_path) -> None:
    """host 工作区没有 A3 本地路径，文件树必须走 A2L。"""

    class _Caller:
        """假 A2L 调用器：按 kind 返回文件树/stat/读取等宿主侧结果。"""

        def __init__(self) -> None:
            """初始化调用记录列表。"""
            self.calls: list[tuple] = []

        def call(self, kind, *, workspace, payload, grant_id=""):
            """记录调用并按操作类型返回假宿主结果。"""
            self.calls.append((kind, workspace, payload))
            if kind == "host.list_dir":
                return {
                    "entries": [
                        {"kind": "f", "path": "a.txt"},
                        {"kind": "d", "path": "src"},
                    ]
                }
            if kind == "host.stat":
                return {"exists": True, "is_file": True, "size": 2}
            if kind == "host.read_text":
                return {"text": "hi"}
            if kind == "host.read_chunk":
                import base64

                return {
                    "data_b64": base64.b64encode(b"hi").decode("ascii"),
                    "next": 2,
                    "size": 2,
                    "eof": True,
                }
            raise AssertionError(kind)

    class _Acceptor:
        """按 a2l_id 分发调用器的替身，仅识别 a2l-1。"""

        def __init__(self, caller: _Caller) -> None:
            """保存绑定的调用者桩。"""
            self.caller = caller

        def caller_for(self, a2l_id: str):
            """仅对已知 a2l_id 返回调用者。"""
            return self.caller if a2l_id == "a2l-1" else None

    caller = _Caller()
    app = FastAPI()
    app.state.host_broker_acceptor = _Acceptor(caller)
    runtime = _Runtime()

    async def close(_runtime) -> None:
        """关闭测试运行时。"""
        await _runtime.aclose()

    register_workspace_routes(
        app,
        WorkspaceDeps(
            context=lambda request: AgentContext(
                workspace="",
                workspace_kind="host",
                workspace_id="ws-1",
                a2l_id="a2l-1",
                root_handle="h-1",
            ),
            new_runtime=lambda context: runtime,
            close_runtime=close,
            reject_active=lambda context, thread_id: None,
            settings=Settings(
                _env_file=None,
                audit_dir=str(tmp_path / "audit"),
                checkpoint_path=":memory:",
            ),
        ),
    )
    client = TestClient(app)

    listing = client.get("/v1/files").json()
    assert [item["name"] for item in listing["entries"]] == [
        "src",
        "a.txt",
    ]
    content = client.get("/v1/file?path=a.txt").json()
    assert content["content"] == "hi"
    assert content["size"] == 2
    assert caller.calls[0][1] == {
        "workspace_id": "ws-1",
        "kind": "host",
        "root_handle": "h-1",
    }


def test_git_and_project_routes(tmp_path, monkeypatch) -> None:
    """git/project 路由透传底层结果；git 抛 BrowseError 时映射为 503。"""
    from ubismart.servers.agent_server_routes import workspace as routes

    runtime = _Runtime()
    client, _ = _workspace_client(tmp_path, runtime)
    monkeypatch.setattr(
        routes, "git_summary", lambda workspace, diff=False: {"branch": "main"}
    )
    monkeypatch.setattr(
        routes, "probe_project", lambda workspace: {"kind": "python"}
    )

    assert client.get("/v1/git?diff=true").json() == {"branch": "main"}
    assert client.get("/v1/project").json() == {
        "kind": "python",
        "desktop_mode": False,
    }

    def boom(*args, **kwargs):
        """模拟仓库探测失败并抛出 BrowseError。"""
        raise routes.BrowseError("not a repo")

    monkeypatch.setattr(routes, "git_summary", boom)
    assert client.get("/v1/git").status_code == 503


def test_snapshots_diff_and_restore(tmp_path) -> None:
    """快照列表、diff 与两类恢复（按前缀/按路径）都命中；快照失败映射 503。"""
    runtime = _Runtime()
    client, _ = _workspace_client(tmp_path, runtime)

    assert client.get("/v1/snapshots?thread_id=t1").json()["snapshots"] == [
        {"snapshot_id": "s1", "path": "a.txt"}
    ]
    assert client.get("/v1/diff?thread_id=t1&path=a.txt").json() == {
        "diff": "diff:a.txt"
    }
    assert client.post(
        "/v1/restore", json={"thread_id": "t1", "prefix": "p"}
    ).json()["results"][0]["ok"] is True
    assert client.post(
        "/v1/restore", json={"thread_id": "t1", "path": "a.txt"}
    ).json()["ok"] is True

    runtime.fail = "snapshots"
    assert client.get("/v1/snapshots?thread_id=t1").status_code == 503


def test_uploads_limits_and_listing(tmp_path) -> None:
    """上传受单文件/单次数/总量限制，超限 413；列表统计已用字节与相对路径。"""
    runtime = _Runtime()
    client, workspace = _workspace_client(
        tmp_path,
        runtime,
        web_max_upload_files=1,
        web_max_upload_bytes=4,
        web_max_upload_total_bytes=100,
    )

    too_many = client.post(
        "/v1/uploads/t1",
        files=[
            ("files", ("a.txt", b"a", "text/plain")),
            ("files", ("b.txt", b"b", "text/plain")),
        ],
    )
    assert too_many.status_code == 413

    too_large = client.post(
        "/v1/uploads/t1",
        files={"files": ("a.txt", b"12345", "text/plain")},
    )
    assert too_large.status_code == 413

    ok = client.post(
        "/v1/uploads/t1",
        files={"files": ("a.txt", b"123", "text/plain")},
    )
    assert ok.status_code == 200
    assert ok.json()["uploads"][0]["name"] == "a.txt"

    base = workspace / ".agent" / "uploads" / "t1"
    base.mkdir(parents=True, exist_ok=True)
    (base / "old.txt").write_bytes(b"x" * 10)
    listed = client.get("/v1/uploads/t1").json()
    assert listed["used_bytes"] == 10
    assert listed["uploads"][0]["relative_path"].startswith(".agent/uploads/t1/")


def test_uploads_total_quota_and_delete(tmp_path) -> None:
    """会话累计配额满时拒绝新上传；删除成功返回字节数，缺失 404、越界 422。"""
    runtime = _Runtime()
    client, workspace = _workspace_client(
        tmp_path,
        runtime,
        web_max_upload_bytes=100,
        web_max_upload_total_bytes=10,
    )
    base = workspace / ".agent" / "uploads" / "t1"
    base.mkdir(parents=True, exist_ok=True)
    (base / "old.txt").write_bytes(b"x" * 10)

    quota = client.post(
        "/v1/uploads/t1",
        files={"files": ("new.txt", b"y", "text/plain")},
    )
    assert quota.status_code == 413

    target = base / "old.txt"
    assert client.request(
        "DELETE",
        "/v1/uploads/t1",
        json={"path": ".agent/uploads/t1/old.txt"},
    ).json() == {"ok": True, "bytes": 10}
    assert not target.exists()

    missing = client.request(
        "DELETE",
        "/v1/uploads/t1",
        json={"path": ".agent/uploads/t1/old.txt"},
    )
    assert missing.status_code == 404
    traversal = client.request(
        "DELETE",
        "/v1/uploads/t1",
        json={"path": "../outside.txt"},
    )
    assert traversal.status_code == 422


def test_reject_active_is_called_for_restore(tmp_path) -> None:
    """恢复前会调用 reject_active 守卫；运行中触发 409 且不关闭 runtime。"""
    runtime = _Runtime()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    app = FastAPI()

    async def close(runtime) -> None:
        """关闭测试运行时。"""
        await runtime.aclose()

    def reject(context, thread_id):
        """模拟运行中拒绝，抛出 409。"""
        raise HTTPException(status_code=409, detail="运行中")

    register_workspace_routes(
        app,
        WorkspaceDeps(
            context=lambda request: AgentContext(workspace=str(workspace)),
            new_runtime=lambda context: runtime,
            close_runtime=close,
            reject_active=reject,
            settings=Settings(_env_file=None, wsl_workspace=str(workspace)),
        ),
    )
    response = TestClient(app).post(
        "/v1/restore", json={"thread_id": "t1"}
    )
    assert response.status_code == 409
    assert runtime.closed == 0
