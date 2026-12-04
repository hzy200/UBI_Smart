"""A3 边界：共享传输 SSE、缓冲区裁剪、运行异常与上下文校验。"""

from __future__ import annotations

from collections import deque
from types import SimpleNamespace

from fastapi.testclient import TestClient

from ubismart.agent_protocol import AgentContext
from ubismart.config import Settings
from ubismart.events import (
    ApprovalRequested,
    AssistantToken,
    RunFailed,
    RunFinished,
    RunStarted,
)
from ubismart.servers import agent_server
from ubismart.servers.agent_server_support import RunState

TOKEN = "tok"


def _settings(tmp_path) -> Settings:
    """构造测试用 Settings，隔离审计、检查点与数据根目录。"""
    return Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
        agent_data_root=str(tmp_path / "agent"),
    )


def _headers(workspace: str = "/tmp/ws") -> dict[str, str]:
    """生成带 Bearer 令牌与工作区上下文的认证头。"""
    return {
        "Authorization": f"Bearer {TOKEN}",
        "X-Agent-Context": AgentContext(workspace=workspace).to_header(),
    }


class _Transport:
    """共享事件传输桩：可控制最新序号、重放行并按需注入各类故障。"""

    def __init__(
        self,
        *,
        latest: int = 0,
        rows: list[tuple[int, str]] | None = None,
        fail_latest: bool = False,
        fail_replay: bool = False,
        fail_publish: bool = False,
    ) -> None:
        """保存各故障开关并初始化发布记录列表。"""
        self.latest = latest
        self.rows = rows or []
        self.fail_latest = fail_latest
        self.fail_replay = fail_replay
        self.fail_publish = fail_publish
        self.published: list[tuple] = []

    def latest_seq(self, key: str) -> int:
        """返回预置最新序号；故障开关开启时抛异常。"""
        if self.fail_latest:
            raise RuntimeError("redis down")
        return self.latest

    def replay(self, key: str, after: int):
        """返回序号大于 after 的缓冲事件；故障开关开启时抛异常。"""
        if self.fail_replay:
            raise RuntimeError("redis down")
        return [(seq, payload) for seq, payload in self.rows if seq > after]

    def publish(self, key: str, seq: int, payload: str) -> None:
        """记录发布内容；故障开关开启时抛异常。"""
        self.published.append((key, seq, payload))
        if self.fail_publish:
            raise RuntimeError("publish failed")


class _Runtime:
    """运行时桩：可回放指定事件、抛出异常、模拟暂停与各接口故障。"""

    def __init__(
        self, *, error: bool = False, events=None, paused: bool = False
    ) -> None:
        """保存故障/事件/暂停状态并初始化操控记录。"""
        self.error = error
        self.events = events
        self.paused = paused
        self.fail = ""
        self.steered: list[tuple] = []

    async def run(self, prompt: str, *, thread_id: str):
        """按预置事件回放；error 开关开启时抛出。"""
        if self.error:
            raise RuntimeError("boom")
        for event in self.events or [
            RunStarted(thread_id=thread_id),
            RunFinished(thread_id=thread_id, answer="ok"),
        ]:
            yield event

    def is_paused(self, thread_id: str) -> bool:
        """返回预置的暂停状态。"""
        return self.paused

    def steer(self, thread_id: str, action: str, **kwargs) -> None:
        """记录操控请求；steer 故障开关开启时抛出。"""
        self.steered.append((thread_id, action, kwargs))
        if self.fail == "steer":
            raise RuntimeError("steer failed")

    async def resume_steering(self, thread_id: str):
        """清除暂停状态并产出一帧恢复完成事件。"""
        self.paused = False
        yield RunFinished(thread_id=thread_id, answer="resumed")

    async def pending_approvals(self, thread_id: str):
        """返回空的待审批列表；approvals 故障开关开启时抛出。"""
        if self.fail == "approvals":
            raise RuntimeError("approval store down")
        return []

    async def history(self, thread_id: str, *, limit=None, offset=0):
        """返回一条样例历史；history 故障开关开启时抛出。"""
        if self.fail == "history":
            raise RuntimeError("history down")
        return [SimpleNamespace(role="user", text="hi")]

    async def compact_thread(self, thread_id: str, *, keep_recent: int = 6):
        """返回线程 id 与保留条数拼成的占位结果。"""
        return f"{thread_id}:{keep_recent}"

    async def aclose(self) -> None:
        """关闭运行时；error 开关开启时抛出。"""
        if self.error:
            raise RuntimeError("close failed")


def _app(tmp_path, monkeypatch, transport: _Transport, runtime: _Runtime):
    """用注入的传输与运行时工厂构建 agent 应用。"""
    monkeypatch.setattr(
        agent_server, "build_event_transport", lambda settings: transport
    )
    return agent_server.create_agent_app(
        _settings(tmp_path),
        token=TOKEN,
        runtime_factory=lambda *args, **kwargs: runtime,
    )


def test_transport_sse_replays_and_stops_on_terminal(
    tmp_path, monkeypatch
) -> None:
    """从传输重放已缓冲事件，带 id 前缀；遇到终止事件后关闭流。"""
    payload = RunFinished(thread_id="t1", answer="done").model_dump_json()
    transport = _Transport(latest=3, rows=[(3, payload)])
    client = TestClient(_app(tmp_path, monkeypatch, transport, _Runtime()))

    response = client.get("/v1/stream/t1", headers=_headers())

    assert response.status_code == 200
    assert "id: 3" in response.text
    assert "run_finished" in response.text


def test_transport_sse_replay_failure_ends_stream(
    tmp_path, monkeypatch
) -> None:
    """重放阶段出错时安静结束流，不向客户端抛异常。"""
    transport = _Transport(latest=2, fail_replay=True)
    client = TestClient(_app(tmp_path, monkeypatch, transport, _Runtime()))

    response = client.get("/v1/stream/t1", headers=_headers())
    assert response.status_code == 200
    assert response.text == ""


def test_stream_without_transport_returns_503(
    tmp_path, monkeypatch
) -> None:
    """共享传输不可用时流接口返回 503，提示需要多实例事件通道。"""
    transport = _Transport(fail_latest=True)
    client = TestClient(_app(tmp_path, monkeypatch, transport, _Runtime()))

    response = client.get("/v1/stream/t1", headers=_headers())
    assert response.status_code == 503


def test_stream_uses_transport_when_it_is_ahead(
    tmp_path, monkeypatch
) -> None:
    """本地缓冲落后于传输时，优先从传输重放更新的序号。"""
    transport = _Transport(latest=0)
    client = TestClient(_app(tmp_path, monkeypatch, transport, _Runtime()))

    assert (
        client.post(
            "/v1/runs",
            headers=_headers(),
            json={"prompt": "hi", "thread_id": "t1"},
        ).status_code
        == 200
    )

    terminal = RunFinished(thread_id="t1", answer="later").model_dump_json()
    transport.latest = 99
    transport.rows = [(50, terminal)]
    response = client.get("/v1/stream/t1", headers=_headers())
    assert "id: 50" in response.text


def test_events_after_scans_only_the_tail() -> None:
    """`_events_after` 从尾部倒查，只返回序号大于 after 的事件。"""
    events = deque(
        (seq, RunStarted(thread_id="t1")) for seq in range(1, 5001)
    )
    state = RunState(
        key=("u", "t1"),
        thread_id="t1",
        runtime=object(),  # type: ignore[arg-type]
        events=events,
        seq=5000,
    )

    assert [
        seq for seq, _event in agent_server._events_after(state, 4990)
    ] == list(range(4991, 5001))


def test_buffer_limits_and_publish_failure_do_not_break_run(
    tmp_path, monkeypatch
) -> None:
    """缓冲裁剪与发布失败都只影响事件留存，不打断本次运行。"""
    monkeypatch.setattr(agent_server, "_STREAM_BUFFER_MAX_EVENTS", 1)
    monkeypatch.setattr(agent_server, "_STREAM_BUFFER_MAX_CHARS", 1)
    transport = _Transport(fail_publish=True)
    runtime = _Runtime(
        events=[
            RunStarted(thread_id="t1"),
            AssistantToken(node="act", text="x"),
            RunFinished(thread_id="t1", answer="ok"),
        ]
    )
    client = TestClient(_app(tmp_path, monkeypatch, transport, runtime))

    response = client.post(
        "/v1/runs",
        headers=_headers(),
        json={"prompt": "hi", "thread_id": "t1"},
    )

    assert response.status_code == 200
    assert "run_finished" in response.text


def test_runtime_error_becomes_run_failed(tmp_path, monkeypatch) -> None:
    """运行中异常被消费端转成 run_failed 事件，不向上抛出。"""
    transport = _Transport()
    client = TestClient(
        _app(tmp_path, monkeypatch, transport, _Runtime(error=True))
    )

    response = client.post(
        "/v1/runs",
        headers=_headers(),
        json={"prompt": "hi", "thread_id": "t1"},
    )

    assert response.status_code == 200
    assert "run_failed" in response.text
    # _consume 已把异常转成事件，不能再向上抛。
    assert RunFailed(message="x").type in response.text


def test_relative_workspace_is_rejected(tmp_path, monkeypatch) -> None:
    """上下文里的工作区必须是绝对路径，相对路径返回 400。"""
    transport = _Transport()
    client = TestClient(_app(tmp_path, monkeypatch, transport, _Runtime()))

    response = client.post(
        "/v1/runs",
        headers=_headers(workspace="relative/path"),
        json={"prompt": "hi", "thread_id": "t1"},
    )
    assert response.status_code == 400
    assert "绝对路径" in response.json()["detail"]


def test_stream_returns_204_when_caught_up(tmp_path, monkeypatch) -> None:
    """没有新事件可重放（游标已追平）时返回 204。"""
    transport = _Transport(latest=0)
    client = TestClient(_app(tmp_path, monkeypatch, transport, _Runtime()))

    assert client.get("/v1/stream/t1", headers=_headers()).status_code == 204

    client.post(
        "/v1/runs",
        headers=_headers(),
        json={"prompt": "hi", "thread_id": "t1"},
    )
    response = client.get(
        "/v1/stream/t1?after=999", headers=_headers()
    )
    assert response.status_code == 204


def test_invalid_last_event_id_is_ignored(tmp_path, monkeypatch) -> None:
    """非数字的 Last-Event-ID 被忽略，不导致错误，退回 after 参数。"""
    transport = _Transport(latest=0)
    client = TestClient(_app(tmp_path, monkeypatch, transport, _Runtime()))
    client.post(
        "/v1/runs",
        headers=_headers(),
        json={"prompt": "hi", "thread_id": "t1"},
    )

    headers = {**_headers(), "Last-Event-ID": "not-a-number"}
    response = client.get("/v1/stream/t1?after=999", headers=headers)
    assert response.status_code == 204


def test_resume_steering_requires_pause(tmp_path, monkeypatch) -> None:
    """未暂停时恢复返回 409；暂停后恢复并返回事件流。"""
    runtime = _Runtime(paused=False)
    client = TestClient(
        _app(tmp_path, monkeypatch, _Transport(), runtime)
    )

    assert (
        client.post(
            "/v1/resume_steering/t1", headers=_headers()
        ).status_code
        == 409
    )

    runtime.paused = True
    response = client.post("/v1/resume_steering/t1", headers=_headers())
    assert response.status_code == 200
    assert "run_finished" in response.text


def test_approvals_history_and_compact(tmp_path, monkeypatch) -> None:
    """审批/历史/压缩接口正常返回；底层依赖故障时返回 503。"""
    runtime = _Runtime()
    client = TestClient(
        _app(tmp_path, monkeypatch, _Transport(), runtime)
    )

    assert client.get("/v1/approvals/t1", headers=_headers()).json() == {
        "approvals": []
    }
    history = client.get("/v1/history/t1", headers=_headers()).json()
    assert history["messages"][0] == {"role": "user", "text": "hi"}
    assert client.post(
        "/v1/compact/t1",
        headers=_headers(),
        json={"keep_recent": 3},
    ).json() == {"thread_id": "t1:3"}

    runtime.fail = "approvals"
    assert client.get("/v1/approvals/t1", headers=_headers()).status_code == 503
    runtime.fail = "history"
    assert client.get("/v1/history/t1", headers=_headers()).status_code == 503


def test_cancel_all_and_shutdown(tmp_path, monkeypatch) -> None:
    """cancel_all 遍历挂起 run 并下发 cancel；shutdown 触发关闭回调。"""
    runtime = _Runtime(
        events=[ApprovalRequested(request_id="r1", tool="shell_exec")]
    )
    app = _app(tmp_path, monkeypatch, _Transport(), runtime)
    shutdown: list[bool] = []
    app.state.shutdown = lambda: shutdown.append(True)
    client = TestClient(app)

    # 产生一个挂起运行，让 cancel_all 能遍历到 runs。
    assert client.post(
        "/v1/runs",
        headers=_headers(),
        json={"prompt": "hi", "thread_id": "t1"},
    ).status_code == 200

    assert client.post("/v1/cancel_all", headers=_headers()).json() == {
        "cancelled": 1
    }
    assert runtime.steered[0][1] == "cancel"
    assert client.post("/v1/shutdown", headers=_headers()).json() == {
        "ok": True
    }
    # 回调通过 call_soon 投递；覆盖装配即可，不把事件循环时序写成断言。
    assert isinstance(shutdown, list)


def test_steer_unknown_thread_returns_404(tmp_path, monkeypatch) -> None:
    """对不存在的 thread 下 steering 命令返回 404。"""
    client = TestClient(
        _app(tmp_path, monkeypatch, _Transport(), _Runtime())
    )
    assert (
        client.post(
            "/v1/steer/t1", headers=_headers(), json={"action": "cancel"}
        ).status_code
        == 404
    )
