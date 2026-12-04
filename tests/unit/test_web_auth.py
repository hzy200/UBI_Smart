"""Bearer Token 认证与匿名边界。"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ubismart import __version__
from ubismart.config import Settings
from ubismart.events import ApprovalRequested, RunFinished, RunStarted
from ubismart.identity.tenancy import WebTenant
from ubismart.web import app as web_app
from ubismart.web import local_runtime
from ubismart.web.auth import AuthConfig


def _settings(tmp_path, **overrides) -> Settings:
    """构造隔离的 Web 鉴权测试配置。"""
    return Settings(
        _env_file=None,
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
        web_data_root=str(tmp_path / "web-data"),
        **overrides,
    )


def test_token_config_from_json_and_file(tmp_path) -> None:
    """令牌既可内联 JSON 也可从文件加载；未知令牌认证返回 None。"""
    inline = AuthConfig.from_settings(
        _settings(tmp_path, web_auth_tokens='{"tok-a": "alice"}')
    )
    assert inline.authenticate("tok-a") == "alice"
    assert inline.authenticate("bad") is None

    token_file = tmp_path / "tokens.json"
    token_file.write_text(json.dumps({"tok-b": "bob"}), encoding="utf-8")
    from_file = AuthConfig.from_settings(
        _settings(tmp_path, web_auth_tokens_file=str(token_file))
    )
    assert from_file.authenticate("tok-b") == "bob"


def test_hashed_token_is_supported(tmp_path) -> None:
    """配置可存 sha256 摘要而非明文；认证时按哈希比对，错误令牌仍返回 None。"""
    digest = hashlib.sha256(b"secret-token").hexdigest()
    config = AuthConfig.from_settings(
        _settings(tmp_path, web_auth_tokens=json.dumps({f"sha256:{digest}": "alice"}))
    )

    assert config.authenticate("secret-token") == "alice"
    assert config.authenticate("wrong") is None


def test_bad_token_json_is_rejected(tmp_path) -> None:
    """令牌配置不是合法 JSON 时立即报错（fail-closed），不静默当成空令牌。"""
    with pytest.raises(ValueError, match="不是合法 JSON"):
        AuthConfig.from_settings(
            _settings(tmp_path, web_auth_tokens="{not-json")
        )


def _client_with_tenant(monkeypatch, settings: Settings, config: AuthConfig):
    """构造固定租户与运行时后返回测试客户端。"""
    tenant = WebTenant(
        user="alice",
        multi_user=True,
        workspace="/tmp/ws/alice",
        settings=settings,
    )
    monkeypatch.setattr(
        web_app.TenantManager,
        "for_user",
        lambda self, _user, *, org="": tenant,
    )
    return TestClient(web_app.create_app(settings, config))


def test_api_requires_a_token(monkeypatch, tmp_path) -> None:
    """关闭匿名时 /api 必须带有效 Bearer 令牌：缺失或错误返回 401，正确返回用户与工作区。"""
    settings = _settings(tmp_path)
    client = _client_with_tenant(
        monkeypatch,
        settings,
        AuthConfig(tokens={"tok-a": "alice"}, allow_anonymous_local=False),
    )

    assert client.get("/api/workspace").status_code == 401
    assert (
        client.get(
            "/api/workspace", headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 401
    )

    ok = client.get(
        "/api/workspace", headers={"Authorization": "Bearer tok-a"}
    )
    assert ok.status_code == 200
    assert ok.json() == {"user": "alice", "workspace": "/tmp/ws/alice"}


def test_healthz_is_public(monkeypatch, tmp_path) -> None:
    """健康检查无令牌也应可访问，且回报版本与进程内 agent 状态。"""
    settings = _settings(tmp_path)
    client = _client_with_tenant(
        monkeypatch,
        settings,
        AuthConfig(tokens={"tok-a": "alice"}, allow_anonymous_local=False),
    )

    response = client.get("/healthz")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"] == __version__
    assert body["agent_state"] == "in_process"


def test_loopback_anonymous_is_allowed(tmp_path) -> None:
    """允许本机匿名时，回环地址的请求映射为受信本地用户 local。"""
    config = AuthConfig(tokens={}, allow_anonymous_local=True)
    request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))

    assert config.user_from_request(request).name == "local"


def test_remote_anonymous_is_rejected(tmp_path) -> None:
    """“仅本机匿名”不能外溢到远端地址：非回环来源仍以 401 拒绝。"""
    config = AuthConfig(tokens={}, allow_anonymous_local=True)
    request = SimpleNamespace(
        headers={}, client=SimpleNamespace(host="203.0.113.10")
    )

    with pytest.raises(Exception) as excinfo:
        config.user_from_request(request)

    assert getattr(excinfo.value, "status_code", None) == 401


class _SuspendingRuntime:
    """第一个用户挂起后，另一个用户不能通过同一个 public thread 看到它。"""

    def __init__(self, *_args, **_kwargs) -> None:
        """初始化流活动标志。"""
        self._stream_active = False

    async def run(self, prompt: str, *, thread_id: str):
        """推送开始与审批请求事件。"""
        yield RunStarted(thread_id=thread_id)
        yield ApprovalRequested(request_id="c1", tool="shell_exec", command="ls")

    async def resume(self, thread_id: str, decisions):
        """推送恢复完成事件。"""
        yield RunFinished(thread_id=thread_id, answer="done")

    def is_paused(self, _thread_id: str) -> bool:
        """始终返回未暂停。"""
        return False

    async def aclose(self) -> None:
        """空关闭操作。"""
        return None


def test_threads_are_isolated_between_users(monkeypatch, tmp_path) -> None:
    """同一 thread_id 属于发起它的用户：另一个用户查不到该 thread 的状态。"""
    settings = _settings(
        tmp_path,
        web_auth_tokens=json.dumps({"tok-a": "alice", "tok-b": "bob"}),
    )

    def _tenant_for(self, user, *, org=""):  # noqa: ANN001
        """按用户构造对应租户。"""
        return WebTenant(
            user=user,
            multi_user=True,
            workspace=f"/tmp/ws/{user}",
            settings=settings,
            org=org,
        )

    monkeypatch.setattr(web_app.TenantManager, "for_user", _tenant_for)
    monkeypatch.setattr(local_runtime, "AgentRuntime", _SuspendingRuntime)
    client = TestClient(
        web_app.create_app(
            settings,
            AuthConfig(
                tokens={"tok-a": "alice", "tok-b": "bob"},
                allow_anonymous_local=False,
            ),
        )
    )
    alice = {"Authorization": "Bearer tok-a"}
    bob = {"Authorization": "Bearer tok-b"}

    response = client.post(
        "/api/run",
        json={"prompt": "hi", "thread_id": "shared"},
        headers=alice,
    )
    assert response.status_code == 200
    assert "approval_requested" in response.text

    assert client.get("/api/status/shared", headers=alice).json()["exists"] is True
    assert client.get("/api/status/shared", headers=bob).json()["exists"] is False
