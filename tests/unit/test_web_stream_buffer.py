"""缓冲 SSE：运行由后台任务持有，客户端可以按序号重放。"""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from ubismart import web
from ubismart.config import Settings
from ubismart.control.transport import MemoryEventTransport
from ubismart.events import (
    ApprovalRequested,
    AssistantToken,
    RunFinished,
    RunStarted,
)
from ubismart.web import local_runtime
from ubismart.web.local_runtime import LocalRuntimeRegistry, RuntimeEntry
from ubismart.web.sse import StreamEntry
from ubismart.web.streaming import StreamManager


class FakeRuntime:
    def __init__(
        self,
        *,
        error: Exception | None = None,
        approval: bool = False,
    ) -> None:
        self.error = error
        self.approval = approval
        self.closed = False
        self.resumed = False

    async def run(self, prompt: str, *, thread_id: str):
        yield RunStarted(thread_id=thread_id)
        yield AssistantToken(node="respond", text="hello")
        if self.error is not None:
            raise self.error
        if self.approval:
            yield ApprovalRequested(
                request_id="c1", tool="shell_exec", command="ls"
            )
            return
        yield RunFinished(thread_id=thread_id, answer="hello")

    async def resume(self, thread_id: str, decisions: dict[str, bool]):
        self.resumed = True
        yield RunFinished(thread_id=thread_id, answer="resumed")

    def is_paused(self, thread_id: str) -> bool:
        return False

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
    )


def _frames(text: str) -> list[tuple[int | None, dict]]:
    frames: list[tuple[int | None, dict]] = []
    for frame in text.split("\n\n"):
        seq = None
        data = []
        for line in frame.splitlines():
            if line.startswith("id:"):
                seq = int(line[3:].strip())
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        if data:
            frames.append((seq, json.loads("\n".join(data))))
    return frames


def test_buffered_stream_has_sequence_ids(settings, monkeypatch) -> None:
    runtime = FakeRuntime()
    monkeypatch.setattr(local_runtime, "AgentRuntime", lambda *a, **k: runtime)
    client = TestClient(web.create_app(settings, stream_buffer=True))

    response = client.post("/api/run", json={"prompt": "hi", "thread_id": "t"})
    frames = _frames(response.text)
    assert [seq for seq, _ in frames] == list(
        range(1, len(frames) + 1)
    )
    assert frames[-1][1]["type"] == "run_finished"
    assert runtime.closed is True

    status = client.get("/api/status/t").json()
    assert status["last_seq"] == len(frames)
    assert status["streaming"] is False


def test_buffered_stream_replays_after_sequence(settings, monkeypatch) -> None:
    monkeypatch.setattr(
        local_runtime, "AgentRuntime", lambda *a, **k: FakeRuntime()
    )
    client = TestClient(web.create_app(settings, stream_buffer=True))
    client.post("/api/run", json={"prompt": "hi", "thread_id": "t"})

    replay = client.get("/api/stream/t?after=1")
    frames = _frames(replay.text)
    assert frames
    assert all(seq is not None and seq > 1 for seq, _ in frames)
    assert frames[-1][1]["type"] == "run_finished"


def test_buffered_stream_turns_exceptions_into_run_failed(
    settings, monkeypatch
) -> None:
    runtime = FakeRuntime(error=RuntimeError("boom"))
    monkeypatch.setattr(local_runtime, "AgentRuntime", lambda *a, **k: runtime)
    client = TestClient(web.create_app(settings, stream_buffer=True))

    response = client.post("/api/run", json={"prompt": "hi", "thread_id": "t"})
    frames = _frames(response.text)
    assert frames[-1][1]["type"] == "run_failed"
    assert "boom" in frames[-1][1]["message"]
    assert runtime.closed is True


def test_buffered_approval_keeps_runtime_for_resume(
    settings, monkeypatch
) -> None:
    runtime = FakeRuntime(approval=True)
    monkeypatch.setattr(local_runtime, "AgentRuntime", lambda *a, **k: runtime)
    client = TestClient(web.create_app(settings, stream_buffer=True))

    response = client.post("/api/run", json={"prompt": "hi", "thread_id": "t"})
    run_frames = _frames(response.text)
    assert run_frames[-1][1]["type"] == "approval_requested"
    assert runtime.closed is False
    last_seq = run_frames[-1][0]

    status = client.get("/api/status/t").json()
    assert status["exists"] is True
    assert status["streaming"] is False

    resumed = client.post(
        "/api/resume/t", json={"decisions": {"c1": True}}
    )
    resumed_frames = _frames(resumed.text)
    assert resumed_frames[-1][1]["type"] == "run_finished"
    assert resumed_frames[0][0] == last_seq + 1
    assert runtime.resumed is True
    assert runtime.closed is True


def test_buffer_evicts_old_events_by_size(settings, monkeypatch) -> None:
    class BigRuntime(FakeRuntime):
        async def run(self, prompt: str, *, thread_id: str):
            yield RunStarted(thread_id=thread_id)
            yield AssistantToken(node="act", text="x" * 300)
            yield AssistantToken(node="act", text="y" * 300)
            yield RunFinished(thread_id=thread_id, answer="done")

    from ubismart.web import streaming

    monkeypatch.setattr(streaming, "STREAM_BUFFER_MAX_CHARS", 500)
    monkeypatch.setattr(local_runtime, "AgentRuntime", lambda *a, **k: BigRuntime())
    client = TestClient(web.create_app(settings, stream_buffer=True))
    client.post("/api/run", json={"prompt": "hi", "thread_id": "t"})

    replay = _frames(client.get("/api/stream/t?after=0").text)
    assert replay
    assert replay[0][0] > 1
    assert replay[-1][1]["type"] == "run_finished"


def test_replay_reports_a_buffer_gap(settings, monkeypatch) -> None:
    """重连起点早于缓冲头部时不能静默跳过，必须明确报错。"""

    class BigRuntime(FakeRuntime):
        async def run(self, prompt: str, *, thread_id: str):
            yield RunStarted(thread_id=thread_id)
            yield AssistantToken(node="act", text="x" * 300)
            yield AssistantToken(node="act", text="y" * 300)
            yield RunFinished(thread_id=thread_id, answer="done")

    from ubismart.web import streaming

    monkeypatch.setattr(streaming, "STREAM_BUFFER_MAX_CHARS", 500)
    monkeypatch.setattr(local_runtime, "AgentRuntime", lambda *a, **k: BigRuntime())
    client = TestClient(web.create_app(settings, stream_buffer=True))
    client.post("/api/run", json={"prompt": "hi", "thread_id": "t"})

    # 缓冲已裁掉最旧事件；after=1 的起点早于缓冲头部。
    frames = _frames(client.get("/api/stream/t?after=1").text)
    assert frames[-1][1]["type"] == "run_failed"
    assert "缓冲已裁剪" in frames[-1][1]["message"]


def test_events_after_only_scans_from_the_tail() -> None:
    from ubismart.events import AssistantToken
    from ubismart.web.sse import StreamEntry
    from ubismart.web.sse import events_after as _events_after

    class CountingList(list):
        reads = 0

        def __getitem__(self, index):
            self.reads += 1
            return super().__getitem__(index)

    items = CountingList(
        (seq, AssistantToken(node="act", text=str(seq)))
        for seq in range(1, 5001)
    )
    entry = StreamEntry(
        key=("u", "t"),
        public_thread="t",
        runtime=object(),
        events=items,
    )

    fresh = _events_after(entry, 4998)
    assert [seq for seq, _ in fresh] == [4999, 5000]
    # 只读尾部三项：5000、4999、以及用于断点的 4998。
    assert items.reads <= 4

    assert len(_events_after(entry, 0)) == 5000
    assert _events_after(entry, 6000) == []


def test_resume_rejects_a_finished_stream(settings, monkeypatch) -> None:
    monkeypatch.setattr(
        local_runtime, "AgentRuntime", lambda *a, **k: FakeRuntime()
    )
    client = TestClient(web.create_app(settings, stream_buffer=True))
    client.post("/api/run", json={"prompt": "hi", "thread_id": "t"})
    response = client.post("/api/resume/t", json={"decisions": {}})
    assert response.status_code == 409


def test_stream_endpoint_requires_buffer_mode(settings, monkeypatch) -> None:
    monkeypatch.setattr(
        local_runtime, "AgentRuntime", lambda *a, **k: FakeRuntime()
    )
    client = TestClient(web.create_app(settings))
    assert client.get("/api/stream/t").status_code == 404


def test_transport_replays_after_local_stream_is_gone(
    settings, monkeypatch
) -> None:
    transport = MemoryEventTransport()
    monkeypatch.setattr(
        local_runtime, "AgentRuntime", lambda *a, **k: FakeRuntime()
    )
    first = TestClient(
        web.create_app(
            settings, stream_buffer=True, event_transport=transport
        )
    )
    frames = _frames(
        first.post("/api/run", json={"prompt": "hi", "thread_id": "t"}).text
    )
    last = frames[-1][0]

    # 新 app 实例模拟 A2 重启：本地 streams 为空，事件从传输层重放。
    restarted = TestClient(
        web.create_app(
            settings, stream_buffer=True, event_transport=transport
        )
    )
    replay = _frames(restarted.get("/api/stream/t?after=1").text)
    assert [seq for seq, _ in replay] == list(range(2, last + 1))
    assert replay[-1][1]["type"] == "run_finished"

    assert (
        restarted.get(f"/api/stream/t?after={last}").status_code == 204
    )


def test_transport_sequence_continues_after_restart(
    settings, monkeypatch
) -> None:
    transport = MemoryEventTransport()
    monkeypatch.setattr(
        local_runtime, "AgentRuntime", lambda *a, **k: FakeRuntime()
    )
    first = TestClient(
        web.create_app(
            settings, stream_buffer=True, event_transport=transport
        )
    )
    first_frames = _frames(
        first.post("/api/run", json={"prompt": "hi", "thread_id": "t"}).text
    )
    last = first_frames[-1][0]

    restarted = TestClient(
        web.create_app(
            settings, stream_buffer=True, event_transport=transport
        )
    )
    second_frames = _frames(
        restarted.post(
            "/api/run", json={"prompt": "again", "thread_id": "t"}
        ).text
    )
    assert second_frames[0][0] == last + 1
    assert second_frames[-1][1]["type"] == "run_finished"


def _stream_manager(drops: list) -> StreamManager:
    async def drop(key, runtime):  # noqa: ANN001
        drops.append(runtime)

    return StreamManager(
        transport=None,
        control_store=None,
        push_service=None,
        webhook_service=None,
        lookup_runtime=lambda *_args: None,
        drop_runtime=drop,
    )


def test_full_subscriber_queue_is_counted_not_silent() -> None:
    """订阅者落后时丢帧必须可计数；客户端可用 Last-Event-ID 重放。"""
    from ubismart.platform import observability

    manager = _stream_manager([])
    entry = StreamEntry(key=("u", "t"), public_thread="t", runtime=object())
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    entry.subscribers.append(queue)

    before = observability.snapshot().get("agent_silent_failures_total", 0)
    manager.append_event(entry, AssistantToken(node="act", text="a"))
    manager.append_event(entry, AssistantToken(node="act", text="b"))
    after = observability.snapshot().get("agent_silent_failures_total", 0)

    assert after == before + 1
    assert queue.qsize() == 1


def test_reserve_rejects_a_second_launch() -> None:
    """guard 与 start 之间有 await：同步预留必须挡住第二个并发请求。"""
    manager = _stream_manager([])
    key = ("u", "t")
    manager.reserve(key)

    with pytest.raises(HTTPException) as exc:
        manager.reserve(key)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        manager.guard(key)
    assert exc.value.status_code == 409

    manager.release(key)
    manager.reserve(key)


def test_transport_publish_does_not_block_the_event_loop() -> None:
    """Redis/慢传输的 publish 放到线程池；事件循环仍能跑 ticker。"""

    class _SlowTransport:
        def __init__(self) -> None:
            self.published: list[tuple[str, int]] = []

        def publish(self, key: str, seq: int, payload: str) -> None:
            time.sleep(0.05)
            self.published.append((key, seq))

    transport = _SlowTransport()
    manager = StreamManager(
        transport=transport,
        control_store=None,
        push_service=None,
        webhook_service=None,
        lookup_runtime=lambda *_args: None,
        drop_runtime=lambda *_args: asyncio.sleep(0),
    )
    entry = StreamEntry(
        key=("u", "t"), public_thread="t", runtime=FakeRuntime()
    )

    async def events():
        yield RunStarted(thread_id="t")
        yield RunFinished(thread_id="t", answer="x")

    async def scenario() -> tuple[int, list[int]]:
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            for _ in range(3):
                await asyncio.sleep(0.01)
                ticks += 1

        await asyncio.gather(manager._consume(entry, events()), ticker())
        return ticks, [seq for _key, seq in transport.published]

    ticks, published = asyncio.run(scenario())

    assert ticks == 3
    assert published == [1, 2]


def test_start_consumes_the_reservation() -> None:
    async def scenario():
        drops: list = []
        manager = _stream_manager(drops)
        key = ("u", "t")
        manager.reserve(key)

        async def events():
            yield RunFinished(thread_id="t", answer="x")

        entry = manager.start(key, "t", FakeRuntime(), events())
        assert key not in manager._reserved
        await entry.task
        return drops

    assert len(asyncio.run(scenario())) == 1


def test_consume_does_not_close_a_replaced_or_active_runtime() -> None:
    async def scenario():
        drops: list = []
        manager = _stream_manager(drops)
        key = ("u", "t")
        runtime = FakeRuntime()
        runtime._stream_active = True
        entry = StreamEntry(key=key, public_thread="t", runtime=runtime)
        manager.streams[key] = entry

        async def events():
            yield RunFinished(thread_id="t", answer="x")

        await manager._consume(entry, events())
        return drops, entry

    drops, entry = asyncio.run(scenario())
    assert drops == []
    assert entry.done is True


def test_local_registry_does_not_close_an_active_runtime() -> None:
    registry = LocalRuntimeRegistry(
        allow_write=False,
        governor=None,
        default_access=None,
        approval_mode="ask",
        max_runtimes=4,
        max_per_user=4,
        runtime_ttl=60,
        secret_store_for=lambda _tenant: None,
    )
    key = ("u", "t")
    runtime = FakeRuntime()
    runtime._stream_active = True
    registry.entries[key] = RuntimeEntry(runtime=runtime)

    asyncio.run(registry.drop(key, runtime))
    assert runtime.closed is False
    assert key in registry.entries

    runtime._stream_active = False
    asyncio.run(registry.drop(key, runtime))
    assert runtime.closed is True
    assert key not in registry.entries


def test_transport_replay_stops_at_approval(settings, monkeypatch) -> None:
    class ApprovalRuntime(FakeRuntime):
        async def run(self, prompt: str, *, thread_id: str):
            yield RunStarted(thread_id=thread_id)
            yield ApprovalRequested(
                request_id="c1", tool="shell_exec", command="ls"
            )

    transport = MemoryEventTransport()
    monkeypatch.setattr(
        local_runtime, "AgentRuntime", lambda *a, **k: ApprovalRuntime()
    )
    first = TestClient(
        web.create_app(
            settings, stream_buffer=True, event_transport=transport
        )
    )
    first.post("/api/run", json={"prompt": "hi", "thread_id": "t"})

    restarted = TestClient(
        web.create_app(
            settings, stream_buffer=True, event_transport=transport
        )
    )
    frames = _frames(restarted.get("/api/stream/t").text)
    assert frames[-1][1]["type"] == "approval_requested"
