"""A3 运行状态与 SSE 原语的纯函数契约。"""

from __future__ import annotations

from ubismart.events import (
    ApprovalRequested,
    AssistantToken,
    RunFailed,
    RunFinished,
    SteeringApplied,
)
from ubismart.servers.agent_server_support import (
    RunState,
    _ContextSecretStore,
    _is_suspended,
    _safe_tenant,
    _sse,
    _sse_with_id,
    _terminal_payload,
)


def test_sse_frames_include_optional_id() -> None:
    """SSE 帧以 `data: ` 开头；带 id 时前缀 `id: <n>\\n`，且都以空行结尾。"""
    event = AssistantToken(node="respond", text="hi")
    assert _sse(event).startswith("data: ")
    framed = _sse_with_id(event, 7)
    assert framed.startswith("id: 7\ndata: ")
    assert framed.endswith("\n\n")


def test_suspended_events() -> None:
    """只有审批请求与 pause 属于挂起态；resume 与普通 token 都不是。"""
    assert _is_suspended(ApprovalRequested(request_id="r", tool="t"))
    assert _is_suspended(SteeringApplied(action="pause"))
    assert not _is_suspended(SteeringApplied(action="resume"))
    assert not _is_suspended(AssistantToken(node="act", text="x"))


def test_terminal_payload_shapes() -> None:
    """终态判定：完成/失败/审批/pause 为终态，resume/普通 token/坏 JSON 不是。"""
    for payload in (
        RunFinished(thread_id="t", answer="ok"),
        RunFailed(message="boom"),
        ApprovalRequested(request_id="r", tool="t"),
    ):
        assert _terminal_payload(payload.model_dump_json()) is True

    assert (
        _terminal_payload(SteeringApplied(action="pause").model_dump_json())
        is True
    )
    assert (
        _terminal_payload(SteeringApplied(action="resume").model_dump_json())
        is False
    )
    assert (
        _terminal_payload(AssistantToken(node="act", text="x").model_dump_json())
        is False
    )
    assert _terminal_payload("not-json") is False
    assert _terminal_payload("{}") is False


def test_safe_tenant_filters_and_falls_back() -> None:
    """租户名过滤掉非字母数字字符、空值回落 local，并截断到 64 字符。"""
    assert _safe_tenant("") == "local"
    assert _safe_tenant(None) == "local"  # type: ignore[arg-type]
    assert _safe_tenant("team/a b:c") == "teamabc"
    assert _safe_tenant("a" * 100) == "a" * 64


def test_context_secret_store() -> None:
    """上下文密钥存取：写入即转字符串，删除/缺失都返回空串且 has=False。"""
    store = _ContextSecretStore({"k": "v"})
    assert store.get("k") == "v"
    assert store.has("k") is True
    store.set("x", 123)  # type: ignore[arg-type]
    assert store.get("x") == "123"
    store.delete("k")
    assert store.get("k") == ""
    assert store.has("k") is False
    assert store.has("missing") is False


def test_run_state_defaults() -> None:
    """RunState 的初值：seq/chars 归零、未完成、空事件序列与空订阅者列表。"""
    state = RunState(key=("local", "t1"), thread_id="t1", runtime=object())
    assert state.seq == 0
    assert state.chars == 0
    assert state.done is False
    assert state.events == state.events.__class__()
    assert state.subscribers == []
