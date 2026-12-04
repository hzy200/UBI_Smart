"""Phase B4：独立 Agent Server 与 A2 HTTP 适配。

用 TestClient 驱动 Agent Server 的 SSE 运行/恢复/状态接口，并验证 A2 通过
`HttpAgentClient` 代理到 Agent Server 的生命周期、文件、快照、记忆与上传，
覆盖带序号的事件重放与鉴权错误透传。"""


from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

from ubismart import web
from ubismart.config import Settings
from ubismart.control.agent_client import (
    AgentContext,
    HttpAgentClient,
)
from ubismart.events import (
    ApprovalRequested,
    AssistantToken,
    RunFinished,
    RunStarted,
)
from ubismart.sandbox.snapshots import SnapshotEntry
from ubismart.servers import agent_server
from ubismart.servers.agent_server_routes import state as state_routes
from ubismart.servers.agent_server_routes import workspace as workspace_routes


class FakeRuntime:
    """假 AgentRuntime：按需产出开始/回答/审批/结束事件，并记录是否被关闭。"""

    instances: list[FakeRuntime] = []

    def __init__(self, *args, **kwargs) -> None:
        """记录构造参数并初始化关闭、转向与恢复状态。"""
        self.kwargs = kwargs
        self.closed = False
        self.steered: list[tuple] = []
        self.resumed = False
        FakeRuntime.instances.append(self)

    async def run(self, prompt: str, *, thread_id: str):
        """依次推送开始、token 与完成事件，可选插入审批请求。"""
        yield RunStarted(thread_id=thread_id)
        yield AssistantToken(node="respond", text="hello")
        if self.kwargs.get("_approval"):
            yield ApprovalRequested(
                request_id="c1", tool="shell_exec", command="ls"
            )
            return
        yield RunFinished(thread_id=thread_id, answer="hello")

    async def resume(self, thread_id: str, decisions: dict[str, bool]):
        """标记已恢复并推送完成事件。"""
        self.resumed = True
        yield RunFinished(thread_id=thread_id, answer="resumed")

    async def resume_steering(self, thread_id: str):
        """推送恢复完成事件。"""
        yield RunFinished(thread_id=thread_id, answer="resumed")

    def is_paused(self, thread_id: str) -> bool:
        """始终返回未暂停。"""
        return False

    async def pending_approvals(self, thread_id: str):
        """返回空审批列表。"""
        return []

    async def history(self, thread_id: str, *, limit=None, offset=0):
        """返回一条固定历史消息。"""
        return [SimpleNamespace(role="user", text="hi")]

    def steer(self, thread_id: str, action: str, **kwargs) -> None:
        """记录转向动作。"""
        self.steered.append((thread_id, action))

    def list_snapshots(self, *, limit=20):
        """返回一个固定快照。"""
        return [SnapshotEntry("s1", "a.py")]

    def diff_snapshot(self, *, path=None, snapshot_id=None):
        """返回固定 diff 文本。"""
        return "diff"

    def memories(self, *, scope=None):
        """返回固定记忆条目。"""
        return ["fact"]

    def remember(self, text, *, thread_id="", scope="project"):
        """返回写入后的记忆列表。"""
        return [text]

    def store_upload(self, filename, data, *, thread_id="", max_bytes=0):
        """返回上传路径与字节数。"""
        return {
            "path": f"/tmp/ws/.agent/uploads/{thread_id}/{filename}",
            "relative_path": f".agent/uploads/{thread_id}/{filename}",
            "bytes": len(data),
        }

    async def aclose(self) -> None:
        """标记运行时已关闭。"""
        self.closed = True


def _settings(tmp_path) -> Settings:
    """构造隔离的测试配置：内存 checkpoint、临时审计与数据目录。"""
    return Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
        agent_data_root=str(tmp_path / "agent"),
    )


def _headers(context: AgentContext | None = None) -> dict[str, str]:
    """构造带 Bearer token 与 base64 上下文的请求头。"""
    ctx = context or AgentContext(workspace="/tmp/ws")
    return {
        "Authorization": "Bearer tok",
        "X-Agent-Context": ctx.to_header(),
    }


def _frames(text: str) -> list[tuple[int, dict]]:
    """把 SSE 文本解析成 (序号, 事件 JSON) 列表，忽略空帧。"""
    frames: list[tuple[int, dict]] = []
    for frame in text.split("\n\n"):
        seq = None
        data = []
        for line in frame.splitlines():
            if line.startswith("id:"):
                seq = int(line[3:].strip())
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        if data and seq is not None:
            frames.append((seq, json.loads("\n".join(data))))
    return frames


def _app(tmp_path, monkeypatch, *, approval: bool = False):
    """构造 Agent Server 应用，注入假 runtime 工厂（可让首轮停在审批）。"""
    monkeypatch.setattr(
        "pathlib.Path.mkdir",
        lambda self, parents=False, exist_ok=False: None,
    )
    FakeRuntime.instances = []
    settings = _settings(tmp_path)

    def factory(*args, **kwargs):
        """注入审批开关后构造假运行时。"""
        kwargs["_approval"] = approval
        return FakeRuntime(*args, **kwargs)

    return agent_server.create_agent_app(
        settings, token="tok", runtime_factory=factory
    )


def test_agent_server_run_and_sse(tmp_path, monkeypatch) -> None:
    """运行接口按递增序号推送 SSE，最后一帧是 run_finished，结束后 runtime 被关闭。"""
    app = _app(tmp_path, monkeypatch)
    client = TestClient(app)
    response = client.post(
        "/v1/runs",
        headers=_headers(),
        json={"prompt": "hi", "thread_id": "t1"},
    )
    assert response.status_code == 200
    frames = _frames(response.text)
    assert [seq for seq, _ in frames] == list(range(1, len(frames) + 1))
    assert frames[-1][1]["type"] == "run_finished"
    assert FakeRuntime.instances[0].closed is True

    status = client.get("/v1/status/t1", headers=_headers()).json()
    assert status["exists"] is True
    assert status["streaming"] is False


def test_agent_server_requires_token_and_context(tmp_path, monkeypatch) -> None:
    """缺 token 返回 401，上下文头非法返回 400。"""
    client = TestClient(_app(tmp_path, monkeypatch))
    assert (
        client.post(
            "/v1/runs", json={"prompt": "x", "thread_id": "t"}
        ).status_code
        == 401
    )
    bad = _headers()
    bad["X-Agent-Context"] = "not-base64"
    assert (
        client.post(
            "/v1/runs",
            headers=bad,
            json={"prompt": "x", "thread_id": "t"},
        ).status_code
        == 400
    )


def test_agent_server_approval_resume_keeps_sequence(
    tmp_path, monkeypatch
) -> None:
    """审批暂停后恢复时，事件序号从暂停处继续递增，不重头开始。"""
    app = _app(tmp_path, monkeypatch, approval=True)
    client = TestClient(app)
    first = client.post(
        "/v1/runs",
        headers=_headers(),
        json={"prompt": "hi", "thread_id": "t1"},
    )
    first_frames = _frames(first.text)
    assert first_frames[-1][1]["type"] == "approval_requested"

    resumed = client.post(
        "/v1/resume/t1",
        headers=_headers(),
        json={"decisions": {"c1": True}},
    )
    resumed_frames = _frames(resumed.text)
    assert resumed_frames[0][0] == first_frames[-1][0] + 1
    assert resumed_frames[-1][1]["type"] == "run_finished"
    assert FakeRuntime.instances[0].resumed is True


def test_agent_server_approvals_status_history(tmp_path, monkeypatch) -> None:
    """审批/历史查询可用；对不存在的运行发干预返回 404。"""
    client = TestClient(_app(tmp_path, monkeypatch))
    client.post(
        "/v1/runs",
        headers=_headers(),
        json={"prompt": "hi", "thread_id": "t1"},
    )
    assert client.get(
        "/v1/approvals/t1", headers=_headers()
    ).json() == {"approvals": []}
    history = client.get(
        "/v1/history/t1", headers=_headers()
    ).json()
    assert history["messages"][0]["text"] == "hi"
    assert client.post(
        "/v1/steer/t1", headers=_headers(), json={"action": "cancel"}
    ).status_code == 404


def test_a2_proxies_lifecycle_to_agent_server(tmp_path, monkeypatch) -> None:
    """A2 运行/重放/状态/历史/审批/会话等生命周期接口都代理到 Agent Server。"""
    agent_app = _app(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=agent_app)
    client = HttpAgentClient(
        "http://agent", "tok", transport=transport
    )
    settings = _settings(tmp_path)
    a2 = TestClient(
        web.create_app(settings, agent_client=client)
    )

    response = a2.post(
        "/api/run", json={"prompt": "hi", "thread_id": "t1"}
    )
    assert response.status_code == 200
    frames = _frames(response.text)
    assert frames[-1][1]["type"] == "run_finished"
    assert (
        FakeRuntime.instances[0].kwargs["secret_store"].get("deepseek")
        == "sk-test"
    )
    last = frames[-1][0]

    replay = _frames(a2.get("/api/stream/t1?after=1").text)
    assert replay[0][0] == 2
    assert replay[-1][1]["type"] == "run_finished"
    assert a2.get(f"/api/stream/t1?after={last}").status_code == 204

    status = a2.get("/api/status/t1").json()
    assert status["exists"] is True
    history = a2.get("/api/thread/t1").json()
    assert history["messages"][0]["text"] == "hi"
    assert a2.get("/api/approvals/t1").json() == {"approvals": []}
    rows = a2.get("/api/sessions").json()["sessions"]
    assert rows[0]["title"] == "hi"


def test_a2_proxies_files_snapshots_memory_and_audit(
    tmp_path, monkeypatch
) -> None:
    """A2 把文件列表、快照、记忆、审计与会话上传都代理到对应端点。"""
    agent_app = _app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        workspace_routes,
        "list_directory",
        lambda workspace, path: {
            "path": path,
            "entries": [{"name": "a.py", "path": "a.py", "is_dir": False, "size": 1}],
            "truncated": False,
        },
    )
    monkeypatch.setattr(
        state_routes, "read_records_many", lambda *args, **kwargs: []
    )
    transport = httpx.ASGITransport(app=agent_app)
    client = HttpAgentClient(
        "http://agent", "tok", transport=transport
    )
    settings = _settings(tmp_path)
    a2 = TestClient(web.create_app(settings, agent_client=client))

    files = a2.get(
        "/api/files", params={"thread_id": "t1", "path": "src"}
    ).json()
    assert files["entries"][0]["name"] == "a.py"

    snapshots = a2.get(
        "/api/snapshots", params={"thread_id": "t1"}
    ).json()
    assert snapshots["snapshots"][0]["snapshot_id"] == "s1"

    assert a2.get("/api/memory").json()["facts"] == ["fact"]
    assert a2.get("/api/audit").json()["records"] == []

    a2.post(
        "/api/sessions",
        json={"thread_id": "t1", "workspace": "/tmp/ws"},
    )
    uploaded = a2.post(
        "/api/sessions/t1/uploads",
        files={"files": ("a.txt", b"hi", "text/plain")},
    ).json()
    assert uploaded["uploads"][0]["bytes"] == 2


def test_http_agent_client_surfaces_agent_errors(tmp_path, monkeypatch) -> None:
    """Agent Server 的鉴权错误要原样透传到 A2 调用方，不吞成成功。"""
    agent_app = _app(tmp_path, monkeypatch)
    transport = httpx.ASGITransport(app=agent_app)
    client = HttpAgentClient(
        "http://agent", "wrong-token", transport=transport
    )
    settings = _settings(tmp_path)
    a2 = TestClient(web.create_app(settings, agent_client=client))
    response = a2.post(
        "/api/run", json={"prompt": "hi", "thread_id": "t1"}
    )
    assert response.status_code == 401
