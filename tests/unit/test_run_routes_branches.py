"""运行路由的配额、租约、代理与错误分支（fake RunDeps，不碰 WSL/模型）。"""

from __future__ import annotations

import threading
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from ubismart.config import Settings
from ubismart.control.leases import LeaseHeld
from ubismart.control.store import QuotaExceeded
from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import current_user
from ubismart.web.models import SessionConfig
from ubismart.web.routes.runs import RunDeps, register_run_routes


class _Leases:
    """租约存根：可模拟冲突并记录释放/续租。"""
    def __init__(self) -> None:
        """初始化冲突开关与释放/续租记录。"""
        self.conflict = False
        self.released: list[str] = []
        self.renewed = 0

    def acquire(self, key: str, owner: str, *, ttl_s: int, lease_id: str = ""):
        """获取租约；conflict 为真时抛出 LeaseHeld。"""
        if self.conflict:
            raise LeaseHeld("held")
        return lease_id or "lease-1"

    def active(self, key: str):
        """返回固定的租约视图。"""
        return {"lease_id": "lease-1"}

    def release(self, key: str, lease_id: str) -> None:
        """记录被释放的租约 ID。"""
        self.released.append(lease_id)

    def renew(self, key: str, lease_id: str, *, ttl_s: int) -> None:
        """统计续租调用次数。"""
        self.renewed += 1


class _Control:
    """配额控制存根：可模拟超额并记录预留与结算。"""
    def __init__(self) -> None:
        """初始化预留/结算记录与配额超额开关。"""
        self.reserved: list[dict] = []
        self.settled: list[str] = []
        self.raise_quota = False

    def reserve_quota(self, *args, **kwargs):
        """预留配额；raise_quota 时抛 QuotaExceeded。"""
        if self.raise_quota:
            raise QuotaExceeded({"kind": "tokens", "limit": 1, "used": 1})
        row = {"id": "r1"}
        self.reserved.append(row)
        return row

    def settle_quota(self, reservation_id: str) -> None:
        """记录被结算的预留 ID。"""
        self.settled.append(reservation_id)


class _Runtimes:
    """runtime 注册表存根：记录被丢弃的实例。"""
    contains_value = False

    def __init__(self) -> None:
        """初始化被丢弃实例的记录。"""
        self.dropped: list[tuple[object, object]] = []

    def contains(self, key) -> bool:
        """按 contains_value 模拟是否已有运行时。"""
        return self.contains_value

    def put(self, key, runtime) -> None:
        """空实现：注册运行时不产生副作用。"""
        pass

    async def drop(self, key, runtime) -> None:
        """记录被丢弃的运行时。"""
        self.dropped.append((key, runtime))


class _Runtime:
    """最小 runtime 替身：产出单事件流并支持 steer 报错。"""
    def __init__(self) -> None:
        """初始化关闭状态与可注入的 steer 错误。"""
        self.closed = False
        self.steer_error: Exception | None = None

    async def run(self, prompt: str, *, thread_id: str):
        """产出单个 run_finished 事件。"""
        yield SimpleNamespace(type="run_finished")

    async def resume(self, thread_id: str, decisions: dict[str, bool]):
        """产出单个 run_finished 事件。"""
        yield SimpleNamespace(type="run_finished")

    async def resume_steering(self, thread_id: str):
        """产出单个 run_finished 事件。"""
        yield SimpleNamespace(type="run_finished")

    def is_paused(self, thread_id: str) -> bool:
        """固定返回未挂起。"""
        return False

    def steer(self, *args, **kwargs) -> None:
        """有注入错误时抛出，用于验证错误映射。"""
        if self.steer_error is not None:
            raise self.steer_error

    async def history(self, thread_id, *, limit=None, offset=0):
        """返回单条用户消息的历史。"""
        return [SimpleNamespace(role="user", text="hi")]

    async def aclose(self) -> None:
        """标记 runtime 已关闭。"""
        self.closed = True


class _AgentClient:
    """A3 agent client 存根：记录调用顺序并可注入错误。"""
    def __init__(self) -> None:
        """初始化调用记录、注入错误与固定返回数据。"""
        self.calls: list[str] = []
        self.error: Exception | None = None
        self.approvals_rows: list[dict] = []
        self.history_data = {"messages": [{"role": "user", "text": "hi"}]}

    async def open_run(self, request):
        """记录 open_run；有错误时抛出。"""
        self.calls.append("open_run")
        if self.error:
            raise self.error
        return object()

    async def open_resume(self, *args, **kwargs):
        """记录 open_resume 调用。"""
        self.calls.append("open_resume")
        return object()

    async def open_resume_steering(self, *args, **kwargs):
        """记录 open_resume_steering 调用。"""
        self.calls.append("open_resume_steering")
        return object()

    async def approvals(self, context, thread_id):
        """记录 approvals 并返回预置审批行。"""
        self.calls.append("approvals")
        if self.error:
            raise self.error
        return {"approvals": self.approvals_rows}

    async def status(self, context, thread_id):
        """记录 status 并返回存在且未挂起。"""
        self.calls.append("status")
        if self.error:
            raise self.error
        return {"exists": True, "paused": False}

    async def history(self, context, thread_id, *, limit=None, offset=0):
        """记录 history 并返回固定历史数据。"""
        self.calls.append("history")
        if self.error:
            raise self.error
        return self.history_data

    async def open_stream(self, *args, **kwargs):
        """记录 open_stream；有错误时抛出。"""
        self.calls.append("open_stream")
        if self.error:
            raise self.error
        return object()

    async def steer(self, *args, **kwargs):
        """记录 steer；有错误时抛出。"""
        self.calls.append("steer")
        if self.error:
            raise self.error


class _Approvals:
    """审批合并存根：固定返回 c1 通过。"""
    def merge_decisions(self, **kwargs):
        """固定返回 c1 通过的决定。"""
        return {"c1": True}


def _deps(**overrides) -> RunDeps:
    """构造 RunDeps 与配套桩，支持按关键字覆盖字段。"""
    runtime = _Runtime()
    client = _AgentClient()
    leases = _Leases()
    control = _Control()
    values: dict[str, Any] = {
        "settings": Settings(_env_file=None),
        "client_source": "web",
        "stream_buffer": True,
        "transport": SimpleNamespace(latest_seq=lambda key: 0),
        "streams": {},
        "registry_lock": threading.Lock(),
        "runtimes": _Runtimes(),
        "rate_limit": lambda _user: None,
        "sweep_expired": _async_noop,
        "tenant": lambda _user: SimpleNamespace(
            user="alice",
            workspace="/tmp/ws",
            thread_id=lambda value: value,
        ),
        "config_for": lambda *_a, **_k: SessionConfig(
            thread_id="t", workspace="/tmp/ws", access_mode="read_only"
        ),
        "set_config": lambda *_a, **_k: None,
        "reject_deleted": lambda *_a: None,
        "agent_client": client,
        "agent_context": lambda *_a, **_k: SimpleNamespace(),
        "agent_failure": lambda exc: HTTPException(
            status_code=502, detail=str(exc)
        ),
        "proxy_agent": _proxy,
        "stream_guard": lambda *_a, **_k: None,
        "start_stream": lambda *_a, **_k: object(),
        "buffered_sse": lambda *_a, **_k: _response(),
        "sse_response": lambda *_a, **_k: _response(),
        "get_entry": lambda *_a: None,
        "runtime_for_resume": lambda *_a, **_k: _resume_tuple(runtime),
        "new_runtime": lambda *_a, **_k: runtime,
        "event_key": lambda *_a: "k:t",
        "transport_sse": lambda *_a, **_k: _response(),
        "ops_runtime": lambda *_a, **_k: runtime,
        "run_leases": leases,
        "lease_owner": "app-1",
        "lease_ttl_s": 60,
        "idempotency": None,
        "control_store": control,
        "quota_reserve_tokens": 10,
        "quota_owner": "app-1",
        "approvals": _Approvals(),
        "four_eyes_min_level": 3,
        "record_approval": lambda *_a: None,
    }
    values.update(overrides)
    return RunDeps(**values), runtime, client, leases, control


async def _async_noop(*_args, **_kwargs):
    """异步空操作，作为 sweep 等回调的占位。"""
    return None


async def _resume_tuple(runtime: _Runtime):
    """返回 resume 所需的（键、runtime、是否新建）三元组。"""
    return ("k:t", runtime, False)


async def _proxy(stream, **kwargs):
    """模拟代理：回放审批与终止回调并返回 SSE 响应。"""
    on_event = kwargs.get("on_event")
    if on_event is not None:
        await on_event({"type": "approval_requested", "request_id": "c1"})
    on_terminal = kwargs.get("on_terminal")
    if on_terminal is not None:
        on_terminal()

    async def body():
        """产出单条 run_finished 的 SSE。"""
        yield b'data: {"type":"run_finished"}\n\n'

    return StreamingResponse(body(), media_type="text/event-stream")


def _response() -> StreamingResponse:
    """构造带单条 run_finished 事件的 SSE 响应。"""
    async def body():
        """产出单条 run_finished 的 SSE。"""
        yield b'data: {"type":"run_finished"}\n\n'

    return StreamingResponse(body(), media_type="text/event-stream")


def _client(
    deps: RunDeps, *, raise_server_exceptions: bool = False
) -> TestClient:
    """用给定 RunDeps 注册路由并返回注入认证的 TestClient。"""
    app = FastAPI()
    register_run_routes(app, deps)
    app.dependency_overrides[current_user] = lambda: AuthUser(
        name="alice", tenant="default"
    )
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def test_run_rejects_long_prompt_and_active_runtime() -> None:
    """超长 prompt 返回 413，已有运行时返回 409。"""
    deps, runtime, _client_agent, _leases, _control = _deps(
        agent_client=None
    )
    client = _client(deps)
    assert client.post(
        "/api/run",
        json={"prompt": "x" * (deps.settings.web_max_prompt_chars + 1)},
    ).status_code == 413

    deps.runtimes.contains_value = True
    assert client.post(
        "/api/run", json={"prompt": "hi", "thread_id": "t"}
    ).status_code == 409


def test_run_quota_exceeded_and_release_on_stream_error() -> None:
    """配额耗尽 429；启动流失败 500 并结算预留。"""
    deps, _runtime, _agent, _leases, control = _deps()
    control.raise_quota = True
    client = _client(deps)
    response = client.post(
        "/api/run", json={"prompt": "hi", "thread_id": "t"}
    )
    assert response.status_code == 429

    deps, _runtime, _agent, _leases, control = _deps(
        agent_client=None,
        start_stream=lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("stream broke")
        ),
    )
    client = _client(deps)
    assert client.post(
        "/api/run", json={"prompt": "hi", "thread_id": "t"}
    ).status_code == 500
    assert control.settled == ["r1"]


def test_run_releases_the_stream_reservation_when_start_fails() -> None:
    """启动流失败时释放流预留。"""
    reservations: set[Any] = set()
    released: list[Any] = []

    def reserve(key, *, require_suspended=False):  # noqa: ANN001
        """记录流预留的键。"""
        reservations.add(key)

    def release(key):  # noqa: ANN001
        """记录并移除流预留。"""
        released.append(key)
        reservations.discard(key)

    deps, _runtime, _agent, _leases, _control = _deps(
        agent_client=None,
        stream_reserve=reserve,
        stream_release=release,
        start_stream=lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("stream broke")
        ),
    )
    client = _client(deps)

    assert client.post(
        "/api/run", json={"prompt": "hi", "thread_id": "t"}
    ).status_code == 500

    assert reservations == set()
    assert released


def test_run_quota_failure_drops_the_new_runtime() -> None:
    """run 配额失败时丢弃新建 runtime。"""
    deps, runtime, _agent, _leases, control = _deps(agent_client=None)
    control.raise_quota = True
    client = _client(deps)

    assert client.post(
        "/api/run", json={"prompt": "hi", "thread_id": "t"}
    ).status_code == 429

    assert deps.runtimes.dropped == [(("alice", "t"), runtime)]


def test_resume_quota_failure_drops_only_a_new_runtime() -> None:
    """resume 配额失败只丢弃新建实例，不动已挂起实例。"""
    deps, runtime, _agent, _leases, control = _deps(agent_client=None)
    control.raise_quota = True
    client = _client(deps)

    assert client.post(
        "/api/resume/t", json={"decisions": {}}
    ).status_code == 429
    # 已存在的挂起实例不能因一次配额失败被关闭。
    assert deps.runtimes.dropped == []

    deps2, runtime2, _agent2, _leases2, control2 = _deps(agent_client=None)

    async def created(_user, _thread):  # noqa: ANN001
        """模拟新建挂起实例的 resume 查询。"""
        return ("k:t", runtime2, True)

    deps2 = replace(deps2, runtime_for_resume=created)
    control2.raise_quota = True
    client2 = _client(deps2)

    assert client2.post(
        "/api/resume/t", json={"decisions": {}}
    ).status_code == 429
    assert deps2.runtimes.dropped == [("k:t", runtime2)]


def test_run_via_agent_client_reserves_and_releases() -> None:
    """经 agent client 的 run 会预留配额、结算并释放租约。"""
    deps, _runtime, agent, leases, control = _deps()
    client = _client(deps)
    response = client.post(
        "/api/run", json={"prompt": "hi", "thread_id": "t"}
    )
    assert response.status_code == 200
    assert agent.calls[-1] == "open_run"
    assert control.settled == ["r1"]
    assert leases.released == ["lease-1"]


def test_lease_conflict_returns_409_and_idempotent_detail() -> None:
    """租约冲突返回 409，详情标记幂等。"""
    deps, _runtime, _agent, leases, _control = _deps()
    leases.conflict = True
    client = _client(deps)
    response = client.post(
        "/api/run",
        headers={"Idempotency-Key": "lease-1"},
        json={"prompt": "hi", "thread_id": "t"},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["idempotent"] is True


def test_resume_merges_approvals_and_records() -> None:
    """resume 合并审批决定并落审批记录。"""
    recorded: list[dict] = []
    deps, _runtime, agent, _leases, _control = _deps(
        record_approval=lambda *args: recorded.append(args[-1])
    )
    client = _client(deps)
    response = client.post(
        "/api/resume/t", json={"decisions": {"c1": False}}
    )
    assert response.status_code == 200
    assert agent.calls[-1] == "open_resume"
    assert recorded and recorded[0]["request_id"] == "c1"


def test_status_history_and_approvals_via_agent_client(monkeypatch) -> None:
    """状态/历史/审批代理转发；agent 出错统一 502。"""
    import ubismart.web.routes.runs as runs

    monkeypatch.setattr(
        runs, "load_transcript", lambda *_a, **_k: ([], False)
    )
    deps, _runtime, agent, _leases, _control = _deps()
    client = _client(deps)
    assert client.get("/api/status/t").json()["exists"] is True
    history = client.get("/api/thread/t")
    assert history.status_code == 200, (history.status_code, history.text)
    assert history.json()["messages"][0]["text"] == "hi"
    assert client.get("/api/approvals/t").json() == {"approvals": []}

    agent.error = RuntimeError("agent down")
    assert client.get("/api/status/t").status_code == 502
    assert client.get("/api/thread/t").status_code == 502
    assert client.get("/api/approvals/t").status_code == 502


def test_steer_errors_are_mapped() -> None:
    """steer 的 ValueError→422，其他异常→502。"""
    runtime = _Runtime()
    deps, runtime, _agent, _leases, _control = _deps(
        agent_client=None,
        get_entry=lambda *_a: SimpleNamespace(runtime=runtime),
    )
    client = _client(deps)
    runtime.steer_error = ValueError("bad action")
    assert client.post(
        "/api/steer/t", json={"action": "pause"}
    ).status_code == 422

    runtime.steer_error = RuntimeError("boom")
    assert client.post(
        "/api/steer/t", json={"action": "pause"}
    ).status_code == 502
