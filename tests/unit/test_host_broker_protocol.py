"""A2L 协议帧：版本、校验、错误码与幂等字段。

覆盖编解码往返、请求/响应/错误的字段绑定，以及版本不匹配、未知类型、
缺必填字段、超大或非法 JSON 等被拒绝的路径。
"""

from __future__ import annotations

import json

import pytest

from ubismart.host_broker.protocol import (
    MAX_FRAME_BYTES,
    OP_UNKNOWN,
    PROTOCOL_VERSION,
    PROTOCOL_VERSION_ERROR,
    Frame,
    ProtocolError,
    decode_frame,
    encode_frame,
    make_error,
    make_request,
    make_response,
)


def test_request_roundtrip_keeps_ids_and_payload() -> None:
    """编码再解码后字段完全一致：op_id、workspace 句柄与 payload 都不丢。"""
    frame = make_request(
        "host.read_text",
        op_id="op-1",
        workspace={"workspace_id": "ws-1", "kind": "host", "root_handle": "h-1"},
        payload={"path": "a.py"},
        grant_id="g-1",
        deadline_ms=5000,
    )
    decoded = decode_frame(encode_frame(frame))
    assert decoded == frame
    assert decoded.type == "request"
    assert decoded.op_id == "op-1"
    assert decoded.workspace is not None
    assert decoded.workspace["root_handle"] == "h-1"


def test_response_and_error_helpers_bind_to_request() -> None:
    """响应/错误辅助函数复用请求的 id 与 op_id，便于两端配对。"""
    request = make_request("host.health", op_id="op-1")
    response = make_response(request, data={"ok": True})
    assert response.id == request.id
    assert response.op_id == request.op_id
    assert response.status == "ok"
    error = make_error(request, "DENIED_ZX", "no")
    assert error.status == "error"
    assert error.error_code == "DENIED_ZX"


def test_protocol_version_mismatch_is_rejected() -> None:
    """版本号不匹配直接拒绝，并返回专门的版本错误码。"""
    raw = json.dumps(
        {"v": PROTOCOL_VERSION + 1, "type": "heartbeat", "id": "1"}
    )
    with pytest.raises(ProtocolError) as exc:
        decode_frame(raw)
    assert exc.value.code == PROTOCOL_VERSION_ERROR


def test_unknown_type_is_rejected() -> None:
    """未知帧类型报 OP_UNKNOWN，不能当成合法帧继续处理。"""
    with pytest.raises(ProtocolError) as exc:
        decode_frame(json.dumps({"v": 1, "type": "bogus"}))
    assert exc.value.code == OP_UNKNOWN


def test_request_requires_kind_and_op_id() -> None:
    """请求帧缺 kind/op_id 时按畸形帧处理。"""
    with pytest.raises(ProtocolError) as exc:
        decode_frame(
            json.dumps(
                {"v": PROTOCOL_VERSION, "type": "request", "id": "1"}
            )
        )
    assert exc.value.code == "MALFORMED_FRAME"


def test_oversized_and_malformed_frames_are_rejected() -> None:
    """超长帧与非法 JSON 都在解析阶段被拒。"""
    with pytest.raises(ProtocolError):
        decode_frame("{" + "x" * (MAX_FRAME_BYTES + 1))
    with pytest.raises(ProtocolError):
        decode_frame("not-json")


def test_frame_rejects_non_object_fields() -> None:
    """字段类型不对（如 payload 是列表而非对象）同样拒绝。"""
    raw = json.dumps(
        {
            "v": PROTOCOL_VERSION,
            "type": "request",
            "id": "1",
            "op_id": "o",
            "kind": "host.health",
            "payload": [],
        }
    )
    with pytest.raises(ProtocolError):
        decode_frame(raw)


def test_frame_serialization_omits_empty_fields() -> None:
    """序列化时省略空字段，心跳帧只保留版本、类型与 id。"""
    frame = Frame(type="heartbeat", id="h")
    assert frame.to_dict() == {
        "v": PROTOCOL_VERSION,
        "type": "heartbeat",
        "id": "h",
    }
