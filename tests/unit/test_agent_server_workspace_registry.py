"""RFC-0001：A3 对工作区路径的最终校验。

验证注册表开启时只接受允许根下的 workspace（越界 403、未配根 400），
关闭时保持旧行为；host 工作区不跳过校验，但空 workspace 不被误判越界。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ubismart.agent_protocol import AgentContext
from ubismart.config import Settings
from ubismart.platform.paths import PathGuardError
from ubismart.servers import agent_server

ensure_host_workspace = agent_server.ensure_host_workspace

TOKEN = "tok"


class _Runtime:
    """最小 runtime 桩：只提供路由会触达的只读方法。"""

    def __init__(self, *_args, **_kwargs) -> None:
        """忽略参数，仅作最小 runtime。"""
        pass

    def list_snapshots(self, limit: int = 20):
        """返回空快照列表。"""
        return []

    async def history(self, _thread_id, *, limit=None, offset=0):
        """返回空历史。"""
        return []

    async def aclose(self) -> None:
        """空实现地关闭 runtime。"""
        return None


def _settings(tmp_path, **kwargs) -> Settings:
    """构造隔离的 Settings 并允许按字段覆盖。"""
    base = Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        deepseek_api_key="sk-test",
        wsl_workspace="/srv/ws",
        agent_data_root=str(tmp_path / "agent"),
    )
    return base.model_copy(update=kwargs)


def _app(tmp_path, **kwargs) -> TestClient:
    """构建注入了最小 runtime 的测试客户端。"""
    settings = _settings(tmp_path, **kwargs)
    return TestClient(
        agent_server.create_agent_app(
            settings, token=TOKEN, runtime_factory=_Runtime
        )
    )


def _headers(
    workspace: str, workspace_id: str = ""
) -> dict[str, str]:
    """构造带 Bearer 与 workspace 上下文的请求头。"""
    return {
        "Authorization": f"Bearer {TOKEN}",
        "X-Agent-Context": AgentContext(
            workspace=workspace, workspace_id=workspace_id
        ).to_header(),
    }


def _host_headers(workspace: str) -> dict[str, str]:
    """构造 host 类型 workspace 上下文的请求头。"""
    return {
        "Authorization": f"Bearer {TOKEN}",
        "X-Agent-Context": AgentContext(
            workspace=workspace,
            workspace_id="wid-host",
            workspace_kind="host",
            a2l_id="a2l-local",
            root_handle="h_abc",
        ).to_header(),
    }


class _FakeCaller:
    """acceptor 返回的调用器桩：本文件只关心路径校验，返回空即够。"""

    def call(self, *_args, **_kwargs) -> dict:
        """返回空响应，本文件不关心调用内容。"""
        return {}


def _host_app(tmp_path, monkeypatch, **kwargs) -> TestClient:
    """host 上下文要能构造 runtime，所以给 acceptor 打桩。

    本文件只关心路径校验，桩只需让 `caller_for` 返回非 None。
    """
    monkeypatch.setattr(
        agent_server.HostBrokerAcceptor,
        "caller_for",
        lambda _self, _broker_id: _FakeCaller(),
        raising=True,
    )
    settings = _settings(tmp_path, host_broker_enabled=True, **kwargs)
    return TestClient(
        agent_server.create_agent_app(
            settings, token=TOKEN, runtime_factory=_Runtime
        )
    )


def test_registry_accepts_path_inside_allowed_root(tmp_path) -> None:
    """workspace 位于配置根之内时放行。"""
    client = _app(
        tmp_path,
        workspace_registry=True,
        workspace_root="/srv/ws",
    )
    response = client.get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_headers("/srv/ws/alice/alice/demo", "wid-1"),
    )
    assert response.status_code == 200


def test_registry_rejects_path_outside_allowed_root(tmp_path) -> None:
    """workspace 越出配置根（如 /etc）时返回 403。"""
    client = _app(
        tmp_path,
        workspace_registry=True,
        workspace_root="/srv/ws",
    )
    response = client.get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_headers("/etc"),
    )
    assert response.status_code == 403


def test_registry_requires_configured_root(tmp_path) -> None:
    """注册表开启却没配根时 fail-closed，返回 400。"""
    client = _app(tmp_path, workspace_registry=True, workspace_root="")
    response = client.get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_headers("/srv/ws/alice/alice/demo"),
    )
    assert response.status_code == 400


def test_history_ignores_workspace_root(tmp_path) -> None:
    """旧会话的工作区可能不在新注册表根内，但历史仍要能看。"""
    client = _app(
        tmp_path,
        workspace_registry=True,
        workspace_root="/srv/ws",
    )
    response = client.get(
        "/v1/history/t1",
        headers=_headers("/home/agent/agent-ws"),
    )
    assert response.status_code == 200
    assert response.json() == {"messages": []}


def test_registry_off_keeps_legacy_behavior(tmp_path) -> None:
    """注册表关闭时沿用旧逻辑：A3 自行创建工作区，不受根校验限制。"""
    client = _app(tmp_path, workspace_registry=False)
    # 注册表关闭时 A3 会创建 workspace。A3 是 Linux 语义，workspace 必须是
    # POSIX 绝对路径；用 /tmp 下的唯一目录，避免 /srv 的写权限问题。
    workspace = f"/tmp/ubismart-legacy-{tmp_path.name}"
    response = client.get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_headers(workspace),
    )
    assert response.status_code == 200, response.text


def test_registry_accepts_host_path_inside_allowed_root(
    tmp_path, monkeypatch
) -> None:
    """host 工作区不再跳过 ensure_inside；Windows 形式的根也能对上。"""
    client = _host_app(
        tmp_path,
        monkeypatch,
        workspace_registry=True,
        workspace_root="D:\\ws",
    )
    response = client.get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_host_headers("D:\\ws\\demo"),
    )
    assert response.status_code == 200


def test_registry_rejects_host_path_outside_allowed_root(
    tmp_path, monkeypatch
) -> None:
    """host 工作区越出配置根时同样返回 403。"""
    client = _host_app(
        tmp_path,
        monkeypatch,
        workspace_registry=True,
        workspace_root="D:\\ws",
    )
    response = client.get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_host_headers("D:\\other\\demo"),
    )
    assert response.status_code == 403


def test_registry_requires_root_for_host_too(tmp_path, monkeypatch) -> None:
    """注册表开着却没配根时，host 也 fail-closed。"""
    client = _host_app(
        tmp_path, monkeypatch, workspace_registry=True, workspace_root=""
    )
    response = client.get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_host_headers("D:\\ws\\demo"),
    )
    assert response.status_code == 400


def test_registry_allows_host_without_workspace(
    tmp_path, monkeypatch
) -> None:
    """空 workspace 的 host 上下文不能被根校验误判成越界。

    这是 68310ea 曾用整类跳过 host 校验来规避的场景；现在只放行空值，
    非空路径仍必须走 ensure_inside。
    """
    client = _host_app(
        tmp_path,
        monkeypatch,
        workspace_registry=True,
        workspace_root="/srv/ws",
    )
    response = client.get(
        "/v1/snapshots",
        params={"thread_id": "t1"},
        headers=_host_headers(""),
    )
    assert response.status_code == 200


def test_host_register_skips_workspace_root_check(
    tmp_path, monkeypatch
) -> None:
    """注册请求还没有目录：workspace 为空，不该被路径校验拦下。"""
    client = _host_app(
        tmp_path,
        monkeypatch,
        workspace_registry=True,
        workspace_root="D:\\ws",
    )
    response = client.post(
        "/v1/host-workspaces/register", headers=_host_headers("")
    )
    assert response.status_code == 200
    assert response.json()["a2l_id"] == "a2l-local"


def test_host_workspace_lexical_fallback() -> None:
    """注册表关闭时也要挡住 UNC/设备/相对路径（兜底，不是主防线）。"""
    ensure_host_workspace("")  # 还没选目录
    ensure_host_workspace("D:\\ws\\demo")
    ensure_host_workspace("C:/ws/demo")
    for bad in (
        "\\\\host\\share",
        "//host/share",
        "\\\\.\\PhysicalDrive0",
        "relative/demo",
        "D:\\ws\\\x00demo",
    ):
        with pytest.raises(PathGuardError):
            ensure_host_workspace(bad)


def test_agent_context_header_roundtrip_keeps_workspace_id() -> None:
    """AgentContext 编解码往返后 workspace_id 与 workspace 都不丢。"""
    header = AgentContext(
        tenant="t", user="u", workspace="/srv/ws/x", workspace_id="wid"
    ).to_header()
    restored = AgentContext.from_header(header)
    assert restored.workspace_id == "wid"
    assert restored.workspace == "/srv/ws/x"
