"""桌面 Supervisor：端口、进程清理、握手与失败路径。

不启动真实子进程：`_spawn` 的 Popen 与健康检查都换成本地假对象，
这样 Windows 无 WSL 也能覆盖启动/退出分支。
"""

from __future__ import annotations

import socket
import subprocess
from pathlib import Path

import pytest

from ubismart.desktop import supervisor
from ubismart.desktop.config import LauncherConfig

pytestmark = pytest.mark.regression


class _Stdin:
    """记录写入内容并可标记关闭的 stdin 桩。"""
    def __init__(self) -> None:
        """初始化写入记录与关闭标志。"""
        self.written: list[str] = []
        self.closed = False

    def write(self, text: str) -> None:
        """记录写入的文本。"""
        self.written.append(text)

    def flush(self) -> None:
        """空实现，仅满足接口。"""
        pass

    def close(self) -> None:
        """标记 stdin 已关闭。"""
        self.closed = True


class _Proc:
    """假子进程：按脚本输出握手行并模拟 wait 超时。"""
    def __init__(self, lines: tuple[str, ...], *, timeouts: int = 0) -> None:
        """初始化 stdin、输出迭代器、超时计数与终止/杀死计数。"""
        self.stdin = _Stdin()
        self.stdout = iter(lines)
        self._timeouts = timeouts
        self.terminated = 0
        self.killed = 0

    def wait(self, timeout: float | None = None) -> int:
        """按剩余超时次数抛 TimeoutExpired，否则返回 0。"""
        if self._timeouts:
            self._timeouts -= 1
            raise subprocess.TimeoutExpired("fake", timeout)
        return 0

    def terminate(self) -> None:
        """记录一次温和终止。"""
        self.terminated += 1

    def kill(self) -> None:
        """记录一次强制杀死。"""
        self.killed += 1


def _config(**overrides) -> LauncherConfig:
    """构造带测试默认值的启动配置，允许覆盖字段。"""
    data = {
        "distro": "Ubuntu",
        "workspace": "/home/me/ws",
        "python": "/home/me/venv/bin/python",
    }
    data.update(overrides)
    return LauncherConfig(**data)


def test_env_port_validation(monkeypatch) -> None:
    """环境端口缺失、非法或越界时回退默认值，合法值生效。"""
    assert supervisor._env_port("MISSING", 8790) == 8790
    monkeypatch.setenv("PORT", "not-a-number")
    assert supervisor._env_port("PORT", 8790) == 8790
    for bad in ("0", "70000", "-1"):
        monkeypatch.setenv("PORT", bad)
        assert supervisor._env_port("PORT", 8790) == 8790
    monkeypatch.setenv("PORT", "1234")
    assert supervisor._env_port("PORT", 8790) == 1234


def test_port_available_handles_bind_failure(monkeypatch) -> None:
    """绑定失败报告不可用，正常端口可用。"""
    class _Busy:
        """模拟端口被占用的上下文管理器。"""
        def __enter__(self):
            """返回自身以符合 with 协议。"""
            return self

        def __exit__(self, *args):
            """不吞异常。"""
            return False

        def bind(self, address):
            """抛 OSError 模拟端口占用。"""
            raise OSError("busy")

    real_socket = socket.socket
    monkeypatch.setattr(
        supervisor.socket, "socket", lambda *a, **k: _Busy()
    )
    assert supervisor._port_available(8790) is False

    monkeypatch.setattr(supervisor.socket, "socket", real_socket)
    assert supervisor._port_available(0) is True


def test_stop_proc_variants() -> None:
    """进程干净退出不动作；超时先 terminate，再超时 kill。"""
    clean = _Proc(())
    supervisor._stop_proc(clean, timeout=1)  # type: ignore[arg-type]
    assert clean.terminated == 0

    slow = _Proc((), timeouts=1)
    supervisor._stop_proc(slow, timeout=1)  # type: ignore[arg-type]
    assert slow.terminated == 1
    assert slow.killed == 0

    stuck = _Proc((), timeouts=2)
    supervisor._stop_proc(stuck, timeout=1)  # type: ignore[arg-type]
    assert stuck.terminated == 1
    assert stuck.killed == 1


def test_post_swallows_transport_errors(monkeypatch) -> None:
    """本地 HTTP 连接失败不应向上抛。"""
    def boom(*args, **kwargs):
        """抛 OSError 模拟连接失败。"""
        raise OSError("down")

    monkeypatch.setattr(supervisor, "local_open", boom)
    supervisor._post(1, "tok", "/shutdown")


def test_control_prefix_prefers_packaged_binary(tmp_path, monkeypatch) -> None:
    """优先用打包 exe，其次子目录 exe，最后回退 python -m。"""
    exe = tmp_path / "UBISmartControl.exe"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        supervisor.sys, "executable", str(tmp_path / "python.exe")
    )
    assert supervisor._control_prefix() == [str(exe.resolve())]

    exe.unlink()
    nested = tmp_path / "control" / "UBISmartControl.exe"
    nested.parent.mkdir()
    nested.write_text("", encoding="utf-8")
    assert supervisor._control_prefix() == [str(nested.resolve())]

    nested.unlink()
    assert supervisor._control_prefix() == [
        str(tmp_path / "python.exe"),
        "-m",
        "ubismart.servers.control_server",
    ]


def test_build_control_command_adds_migrate_and_write(
    monkeypatch,
) -> None:
    """有迁移地址且允许写时命令带 --migrate 与 --write。"""
    monkeypatch.setenv("AGENT_CONTROL_DB_URL", "sqlite:///x.db")
    config = _config(allow_write=True)
    command = supervisor.build_control_command(config)
    assert "--migrate" in command
    assert "--write" in command


def test_spawn_handshake_success(tmp_path, monkeypatch) -> None:
    """握手成功时写入 token、关闭 stdin 并检查健康。"""
    proc = _Proc(('{"event": "ready", "port": 4321}\n',))
    monkeypatch.setattr(
        supervisor.subprocess, "Popen", lambda *a, **k: proc
    )
    checked: list[str] = []
    monkeypatch.setattr(
        supervisor, "wait_health", lambda url, timeout_s: checked.append(url)
    )

    result = supervisor._spawn(
        ["cmd"],
        token="tok",
        event="ready",
        port=4321,
        log_path=tmp_path / "x.log",
    )
    assert result is proc
    assert proc.stdin.written == ["tok\n"]
    assert proc.stdin.closed is True
    assert checked == ["http://127.0.0.1:4321/healthz"]


def test_spawn_without_handshake_cleans_up(tmp_path, monkeypatch) -> None:
    """收不到握手时抛错并杀死子进程。"""
    proc = _Proc((), timeouts=2)
    monkeypatch.setattr(
        supervisor.subprocess, "Popen", lambda *a, **k: proc
    )

    with pytest.raises(RuntimeError, match="无输出"):
        supervisor._spawn(
            ["cmd"],
            token="tok",
            event="ready",
            port=4321,
            log_path=tmp_path / "x.log",
        )
    assert proc.killed == 1


def test_start_agent_rejects_invalid_config(tmp_path) -> None:
    """发行版为空或路径非法时拒绝启动。"""
    config = _config(distro="", workspace="relative", python="python3")
    with pytest.raises(RuntimeError, match="发行版"):
        supervisor.start_agent(config, log_path=tmp_path / "x.log")


def test_start_agent_uses_env_port(tmp_path, monkeypatch) -> None:
    """agent 端口取自环境变量，并创建审计与 steering 目录。"""
    directories: list[str] = []
    calls: list[tuple[list[str], int]] = []
    monkeypatch.setenv("AGENT_DESKTOP_AGENT_PORT", "41234")
    monkeypatch.setattr(
        supervisor, "ensure_dir", lambda distro, path: directories.append(path)
    )
    monkeypatch.setattr(supervisor, "home", lambda distro: "/home/me")
    monkeypatch.setattr(supervisor, "_port_available", lambda port: True)
    monkeypatch.setattr(
        supervisor,
        "_spawn",
        lambda command, **kwargs: calls.append((command, kwargs["port"]))
        or object(),
    )

    server = supervisor.start_agent(
        _config(), log_path=tmp_path / "x.log"
    )
    assert server.port == 41234
    assert calls[0][1] == 41234
    assert any("audit" in path for path in directories)
    assert any("steering" in path for path in directories)


def test_start_control_injects_agent_env(tmp_path, monkeypatch) -> None:
    """control 进程注入内部 agent 地址、token 与发行版。"""
    captured: dict[str, object] = {}
    monkeypatch.setattr(supervisor, "_port_available", lambda port: True)

    def fake_spawn(command, *, env=None, **kwargs):
        """捕获命令与环境变量并返回占位进程。"""
        captured["command"] = command
        captured["env"] = env
        return object()

    monkeypatch.setattr(supervisor, "_spawn", fake_spawn)
    server = supervisor.start_control(
        _config(),
        agent_port=8790,
        agent_token="agent-token",
        log_path=tmp_path / "control.log",
        port=8780,
        token="control-token",
    )

    assert server.port == 8780
    assert server.url == "http://127.0.0.1:8780/#token=control-token"
    env = captured["env"]
    assert env["AGENT_INTERNAL_URL"] == "http://127.0.0.1:8790"
    assert env["AGENT_INTERNAL_TOKEN"] == "agent-token"
    assert env["AGENT_WSL_DISTRO"] == _config().distro


def test_start_control_rejects_occupied_port(tmp_path, monkeypatch) -> None:
    """control 端口被占用时拒绝启动。"""
    monkeypatch.setattr(supervisor, "_port_available", lambda port: False)
    with pytest.raises(RuntimeError, match="已被占用"):
        supervisor.start_control(
            _config(),
            agent_port=8790,
            agent_token="t",
            log_path=tmp_path / "control.log",
            port=8780,
        )


def test_server_stop_signals_shutdown(monkeypatch) -> None:
    """停止时先取消全部任务再发关闭信号，随后终止进程。"""
    posted: list[tuple[int, str, str]] = []
    stopped: list[object] = []
    monkeypatch.setattr(
        supervisor,
        "_post",
        lambda port, token, path: posted.append((port, token, path)),
    )
    monkeypatch.setattr(
        supervisor,
        "_stop_proc",
        lambda proc, timeout: stopped.append(proc),
    )

    proc = object()
    agent = supervisor.AgentServer(
        proc=proc, token="t", port=8790, log_path=Path("agent.log")
    )
    agent.stop()
    assert posted == [
        (8790, "t", "/v1/cancel_all"),
        (8790, "t", "/v1/shutdown"),
    ]

    posted.clear()
    control = supervisor.ControlServer(
        proc=proc, token="t", port=8780, log_path=Path("control.log")
    )
    control.stop()
    assert posted == [
        (8780, "t", "/api/desktop/cancel_all"),
        (8780, "t", "/api/desktop/shutdown"),
    ]
    assert stopped == [proc, proc]


def test_default_workspace(monkeypatch) -> None:
    """默认工作区位于 home 下 workspaces/<name>。"""
    monkeypatch.setattr(supervisor, "home", lambda distro: "/home/me")
    assert (
        supervisor.default_workspace(_config(), "demo")
        == "/home/me/.coding-agent/workspaces/demo"
    )


def test_launcher_config_roundtrip_workspace_fields(
    tmp_path, monkeypatch
) -> None:
    """新工作区字段可保存并原样读回。"""
    import json

    from ubismart.desktop import config as desktop_config

    path = tmp_path / "launcher.json"
    monkeypatch.setattr(desktop_config, "config_path", lambda: path)
    cfg = _config(
        workspace_id="wid",
        recent_workspaces=["a", "b"],
        control_db_url="mysql+pymysql://u:p@127.0.0.1/coding_agent",
    )
    cfg.save()
    loaded = LauncherConfig.load()
    assert loaded is not None
    assert loaded.workspace_id == "wid"
    assert loaded.recent_workspaces == ["a", "b"]
    assert loaded.control_db_url.startswith("mysql+pymysql")
    assert json.loads(path.read_text(encoding="utf-8"))["workspace_id"] == "wid"


def test_control_url_can_omit_static_token(tmp_path) -> None:
    """include_token_in_url 决定 URL 是否附带 token。"""
    plain = supervisor.ControlServer(
        proc=object(),  # type: ignore[arg-type]
        token="tok",
        port=8780,
        log_path=tmp_path / "control.log",
        include_token_in_url=False,
    )
    assert plain.url == "http://127.0.0.1:8780/"
    tokenized = supervisor.ControlServer(
        proc=object(),  # type: ignore[arg-type]
        token="tok",
        port=8780,
        log_path=tmp_path / "control.log",
    )
    assert tokenized.url == "http://127.0.0.1:8780/#token=tok"


def test_build_control_command_uses_config_db(monkeypatch) -> None:
    """无环境变量时迁移地址取自配置中的 db。"""
    monkeypatch.delenv("AGENT_CONTROL_DB_URL", raising=False)
    command = supervisor.build_control_command(
        _config(control_db_url="sqlite:///control.db")
    )
    assert "--migrate" in command


def test_start_control_injects_config_db(tmp_path, monkeypatch) -> None:
    """control 注入配置库与迁移库地址并附带 --migrate。"""
    captured: dict[str, object] = {}
    monkeypatch.setattr(supervisor, "_port_available", lambda port: True)
    monkeypatch.setattr(
        supervisor,
        "_spawn",
        lambda command, *, env=None, **kwargs: captured.update(
            {"command": command, "env": env}
        )
        or object(),
    )
    monkeypatch.setenv(
        "AGENT_CONTROL_DB_MIGRATE_URL",
        "mysql+pymysql://m:p@127.0.0.1/db",
    )
    supervisor.start_control(
        _config(control_db_url="mysql+pymysql://u:p@127.0.0.1/db"),
        agent_port=8790,
        agent_token="agent-token",
        log_path=tmp_path / "control.log",
        port=8780,
        token="control-token",
    )
    assert captured["env"]["AGENT_CONTROL_DB_URL"].startswith("mysql")
    assert captured["env"]["AGENT_CONTROL_DB_MIGRATE_URL"].startswith("mysql")
    assert "--migrate" in captured["command"]


def test_start_control_skips_migrate_without_migrator_url(
    tmp_path, monkeypatch
) -> None:
    """缺少迁移地址时不加 --migrate。"""
    captured: dict[str, object] = {}
    monkeypatch.delenv("AGENT_CONTROL_DB_MIGRATE_URL", raising=False)
    monkeypatch.setattr(supervisor, "_port_available", lambda port: True)
    monkeypatch.setattr(
        supervisor,
        "_spawn",
        lambda command, *, env=None, **kwargs: captured.update(
            {"command": command, "env": env}
        )
        or object(),
    )
    supervisor.start_control(
        _config(control_db_url="mysql+pymysql://u:p@127.0.0.1/db"),
        agent_port=8790,
        agent_token="agent-token",
        log_path=tmp_path / "control.log",
        port=8780,
        token="control-token",
    )
    assert "--migrate" not in captured["command"]


def test_start_agent_fails_closed_on_hardening(
    tmp_path, monkeypatch
) -> None:
    """WSL 加固检查失败时拒绝启动 agent。"""
    from ubismart.desktop import hardening

    monkeypatch.setenv("AGENT_WORKSPACE_REGISTRY", "true")
    monkeypatch.setattr(supervisor, "ensure_dir", lambda *a, **k: None)
    monkeypatch.setattr(
        hardening,
        "check",
        lambda *a, **k: hardening.HardeningReport(
            ok=False, problems=["root"]
        ),
    )
    with pytest.raises(RuntimeError, match="WSL 加固"):
        supervisor.start_agent(
            _config(),
            log_path=tmp_path / "agent.log",
            port=8791,
            token="t",
        )


def test_old_launcher_json_is_compatible(tmp_path, monkeypatch) -> None:
    """旧版 launcher.json 缺字段也能加载并使用默认值。"""
    import json

    from ubismart.desktop import config as desktop_config

    path = tmp_path / "launcher.json"
    monkeypatch.setattr(desktop_config, "config_path", lambda: path)
    path.write_text(
        json.dumps(
            {
                "distro": "Ubuntu",
                "workspace": "/home/me/ws",
                "python": "/home/me/venv/bin/python",
                "allow_write": True,
            }
        ),
        encoding="utf-8",
    )
    loaded = LauncherConfig.load()
    assert loaded is not None
    assert loaded.workspace_id == ""
    assert loaded.recent_workspaces == []


def test_agent_env_enables_workspace_defaults(monkeypatch) -> None:
    """未显式设置时提供工作区根、挂载根与导入模式的默认值。"""
    monkeypatch.setattr(supervisor, "home", lambda distro: "/home/me")
    for key in supervisor._WORKSPACE_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_WORKSPACE_REGISTRY", "true")
    env = supervisor._agent_env(_config())
    # 旧会话工作区在 agent-ws 根下，新工作区在 agent-ws/users 下；
    # 允许根本身必须覆盖两者，历史会话才能继续打开/运行。
    assert env["AGENT_WORKSPACE_ROOT"] == "/home/me/agent-ws"
    assert env["AGENT_WORKSPACE_MOUNT_ROOTS"] == "/mnt/"
    assert env["AGENT_WORKSPACE_IMPORT_MODE"] == "copy"


def test_agent_env_passes_explicit_values(monkeypatch) -> None:
    """显式环境变量优先于默认值。"""
    monkeypatch.setattr(supervisor, "home", lambda distro: "/home/me")
    for key in supervisor._WORKSPACE_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_WORKSPACE_ROOT", "/srv/ws")
    monkeypatch.setenv("AGENT_WORKSPACE_MOUNT_ROOTS", "/mnt/e")
    monkeypatch.setenv("AGENT_INTERNAL_HMAC_KEY", "hmac-key")
    env = supervisor._agent_env(_config())
    assert env["AGENT_WORKSPACE_ROOT"] == "/srv/ws"
    assert env["AGENT_WORKSPACE_MOUNT_ROOTS"] == "/mnt/e"
    assert env["AGENT_INTERNAL_HMAC_KEY"] == "hmac-key"
    assert "AGENT_WORKSPACE_REGISTRY" not in env
