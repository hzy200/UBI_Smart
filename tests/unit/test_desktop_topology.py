"""Phase D2：Windows A2 + WSL A3 的启动拓扑与看门狗。"""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from ubismart import AGENT_API_VERSION, __version__
from ubismart.config import Settings
from ubismart.control.protocol import AgentMeta
from ubismart.desktop.config import LauncherConfig
from ubismart.desktop.watchdog import WatchTarget, supervise_many
from ubismart.servers import agent_server


def test_agent_server_cancel_all_and_shutdown(tmp_path) -> None:
    """cancel_all/shutdown 需 Bearer token：缺省 401，合法时返回预期响应。"""
    settings = Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        agent_data_root=str(tmp_path / "agent"),
    )
    client = TestClient(agent_server.create_agent_app(settings, token="tok"))
    assert client.post("/v1/cancel_all").status_code == 401
    headers = {"Authorization": "Bearer tok"}
    assert client.post("/v1/cancel_all", headers=headers).json() == {
        "cancelled": 0
    }
    assert client.post("/v1/shutdown", headers=headers).json() == {
        "ok": True
    }


def _config() -> LauncherConfig:
    """构造固定的桌面启动配置（发行版/工作区/解释器）。"""
    return LauncherConfig(
        distro="Ubuntu",
        workspace="/home/me/ws",
        python="/home/me/venv/bin/python",
    )


def test_start_control_injects_agent_endpoint(
    tmp_path, monkeypatch
) -> None:
    """启动控制面时注入内部 agent 地址与 token，并以 desktop 模式传参。"""
    import ubismart.desktop.supervisor as supervisor

    captured: dict = {}

    def fake_spawn(
        command, *, token, event, port, log_path, env=None, timeout=20.0
    ):
        """spawn 桩：记录命令/端口/环境并返回占位进程。"""
        captured.update(
            command=command,
            token=token,
            event=event,
            port=port,
            env=env,
        )
        return object()

    monkeypatch.setattr(supervisor, "_port_available", lambda port: True)
    monkeypatch.setattr(supervisor, "_spawn", fake_spawn)

    server = supervisor.start_control(
        _config(),
        agent_port=8790,
        agent_token="agent-token",
        log_path=tmp_path / "control.log",
        port=8780,
    )

    assert server.port == 8780
    assert captured["event"] == "coding_agent_control_plane"
    assert captured["port"] == 8780
    assert captured["env"]["AGENT_INTERNAL_URL"] == "http://127.0.0.1:8790"
    assert captured["env"]["AGENT_INTERNAL_TOKEN"] == "agent-token"
    assert "--desktop" in captured["command"]
    assert "--token-stdin" in captured["command"]


class _Proc:
    """进程桩：poll 固定返回预设退出码。"""

    def __init__(self, code: int | None) -> None:
        """保存退出码。"""
        self.code = code

    def poll(self) -> int | None:
        """返回预设退出码（None 表示仍在运行）。"""
        return self.code


class _Server:
    """控制面服务器桩：只暴露被看门狗读取的 proc。"""

    def __init__(self, code: int | None) -> None:
        """用给定退出码构造进程桩。"""
        self.proc = _Proc(code)


class _Event:
    """停止事件桩：用布尔标记模拟 threading.Event。"""

    def __init__(self) -> None:
        """初始为未停止。"""
        self.stopped = False

    def is_set(self) -> bool:
        """返回是否已停止。"""
        return self.stopped

    def wait(self, timeout: float) -> bool:
        """忽略超时，直接返回停止状态。"""
        return self.stopped


def test_supervise_many_restarts_crashed_target() -> None:
    """目标进程崩溃时看门狗调用 restart，重启成功并停止。"""
    event = _Event()
    restarted: list[str] = []

    def restart():
        """重启桩：记录调用、置停止标记并返回新服务器。"""
        restarted.append("agent")
        event.stopped = True
        return _Server(None)

    target = WatchTarget("agent", _Server(1), restart)
    result = supervise_many(
        [target],
        event,
        poll_interval=0,
        backoff=(0,),
        sleep=lambda seconds: None,
    )
    assert result == "stopped"
    assert restarted == ["agent"]


def test_supervise_many_reports_failed_target() -> None:
    """重启持续失败时看门狗返回 failed:<name>。"""
    event = _Event()

    def restart():
        """重启桩：始终抛错以模拟无法恢复。"""
        raise RuntimeError("always")

    target = WatchTarget("control", _Server(1), restart)
    result = supervise_many(
        [target],
        event,
        poll_interval=0,
        backoff=(0, 0),
        sleep=lambda seconds: None,
    )
    assert result == "failed:control"


class _FakeAgent:
    """agent 客户端桩：首次探测失败、之后返回兼容元数据。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def probe(self) -> AgentMeta:
        """首次抛错模拟宕机，之后返回兼容的 AgentMeta。"""
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("agent down")
        return AgentMeta.from_dict(
            {
                "service": "agent-server",
                "version": __version__,
                "api_version": AGENT_API_VERSION,
                "execution_backend": "local",
                "capabilities": {"run_lifecycle": ["runs"]},
            }
        )

    async def aclose(self) -> None:
        """关闭客户端；桩无资源需释放。"""
        return None


def test_a2_probe_recovers_after_agent_restart(
    tmp_path, monkeypatch
) -> None:
    """agent 重启后 A2 周期探测能把健康状态从宕机恢复为 ok。"""
    from ubismart import web
    from ubismart.web import app as web_app

    monkeypatch.setattr(web_app, "AGENT_PROBE_INTERVAL_S", 0.01)
    settings = Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        agent_data_root=str(tmp_path / "agent"),
    )
    fake = _FakeAgent()
    app = web.create_app(settings, agent_client=fake)

    with TestClient(app) as client:
        deadline = time.monotonic() + 2.0
        state = "unknown"
        while time.monotonic() < deadline:
            state = client.get("/healthz").json()["agent_state"]
            if state == "ok":
                break
            time.sleep(0.01)

    assert state == "ok"
    assert fake.calls >= 2
