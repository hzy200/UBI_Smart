"""M4：A2→A3 context HMAC 签名。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ubismart.agent_protocol import (
    AgentContext,
    sign_context,
    verify_context,
)
from ubismart.config import Settings
from ubismart.control.agent_client import HttpAgentClient
from ubismart.servers import agent_server

TOKEN = "tok"
KEY = "hmac-secret"


class _Runtime:
    """最小 runtime 替身：让 app 能装配快照路由又不必构造真实运行时。"""

    def __init__(self, *_args, **_kwargs) -> None:
        """接受并忽略构造参数，满足 app 装配接口。"""
        pass

    def list_snapshots(self, limit: int = 20):
        """返回空快照列表，避免路由访问真实存储。"""
        return []

    async def aclose(self) -> None:
        """异步关闭为空操作。"""
        return None


def _settings(tmp_path, *, key: str = KEY) -> Settings:
    """构造带内部 HMAC key 的 A3 配置，默认使用测试密钥。"""
    return Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
        agent_data_root=str(tmp_path / "agent"),
        agent_internal_hmac_key=key,
    )


def _app(tmp_path, *, key: str = KEY) -> TestClient:
    """用假 runtime 装配 A3 应用，供各验签用例直接打快照端点。"""
    return TestClient(
        agent_server.create_agent_app(
            _settings(tmp_path, key=key),
            token=TOKEN,
            runtime_factory=_Runtime,
        )
    )


def _headers(*, signature: str | None) -> dict[str, str]:
    """构造带 Bearer 与上下文头的请求头，可选附加签名头。"""
    context = AgentContext(workspace="/tmp/ws")
    header = context.to_header()
    data = {
        "Authorization": f"Bearer {TOKEN}",
        "X-Agent-Context": header,
    }
    if signature is not None:
        data["X-Agent-Signature"] = signature
    return data


def test_sign_and_verify() -> None:
    """签名对正确 key 校验通过，换 key 或空签名失败；两端都空视为未启用（True）。"""
    header = AgentContext(workspace="/tmp/ws").to_header()
    signature = sign_context(header, KEY)
    assert verify_context(header, signature, KEY) is True
    assert verify_context(header, signature, "other") is False
    assert verify_context(header, "", KEY) is False
    assert verify_context(header, "", "") is True


def test_required_mode_is_fail_closed() -> None:
    """要求验签却没配 key：必须拒绝，不能退化成"只靠 Bearer token"。"""
    header = AgentContext(workspace="/tmp/ws").to_header()
    signature = sign_context(header, KEY)
    assert verify_context(header, signature, KEY, required=True) is True
    assert verify_context(header, signature, "other", required=True) is False
    assert verify_context(header, "", "", required=True) is False
    assert verify_context(header, signature, "", required=True) is False


def test_app_refuses_to_start_when_required_key_is_missing(tmp_path) -> None:
    """要求验签却没配密钥时，应用构造阶段就应报错，而不是运行时降级放行。"""
    with pytest.raises(ValueError):
        agent_server.create_agent_app(
            _settings(tmp_path, key=""),
            token=TOKEN,
            runtime_factory=_Runtime,
            hmac_required=True,
        )


def test_required_mode_rejects_unsigned_context(tmp_path) -> None:
    """required 模式下缺签名的请求返回 401（不能只靠 Bearer 通过）。"""
    client = TestClient(
        agent_server.create_agent_app(
            _settings(tmp_path),
            token=TOKEN,
            runtime_factory=_Runtime,
            hmac_required=True,
        )
    )
    response = client.get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_headers(signature=None),
    )
    assert response.status_code == 401


def test_client_adds_signature_header() -> None:
    """A2 客户端配了 hmac_key 时，请求头里的签名应等于对上下文头的签名结果。"""
    client = HttpAgentClient(
        "http://127.0.0.1:1", TOKEN, hmac_key=KEY
    )
    context = AgentContext(workspace="/tmp/ws")
    headers = client._headers(context)
    assert headers["X-Agent-Signature"] == sign_context(
        context.to_header(), KEY
    )


def test_client_without_key_has_no_signature() -> None:
    """客户端未配 hmac_key 时不附加签名头（兼容关闭验签的部署）。"""
    client = HttpAgentClient("http://127.0.0.1:1", TOKEN)
    headers = client._headers(AgentContext(workspace="/tmp/ws"))
    assert "X-Agent-Signature" not in headers


def test_agent_rejects_missing_signature(tmp_path) -> None:
    """配了 key 的 A3 收到无签名请求时返回 401。"""
    response = _app(tmp_path).get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_headers(signature=None),
    )
    assert response.status_code == 401


def test_agent_rejects_bad_signature(tmp_path) -> None:
    """签名错误的请求返回 401。"""
    response = _app(tmp_path).get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_headers(signature="bad"),
    )
    assert response.status_code == 401


def test_agent_accepts_valid_signature(tmp_path) -> None:
    """签名正确时快照端点正常返回 200。"""
    header = AgentContext(workspace="/tmp/ws").to_header()
    response = _app(tmp_path).get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "X-Agent-Context": header,
            "X-Agent-Signature": sign_context(header, KEY),
        },
    )
    assert response.status_code == 200


def test_key_disabled_keeps_backward_compatibility(tmp_path) -> None:
    """未配 key（关闭验签）时，无签名请求仍可访问，保持向后兼容。"""
    response = _app(tmp_path, key="").get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_headers(signature=None),
    )
    assert response.status_code == 200
