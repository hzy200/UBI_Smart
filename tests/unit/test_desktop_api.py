"""Phase 3：桌面桥的参数校验与命令构造。"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import types

import pytest

from ubismart.desktop import api as desktop_api
from ubismart.desktop.config import LauncherConfig

TRUSTED = "http://127.0.0.1:8780"


def _config() -> LauncherConfig:
    """构造测试用 LauncherConfig。"""
    return LauncherConfig(
        distro="CodingAgent",
        workspace="/home/agent/.coding-agent/workspaces/default",
        python="/opt/coding-agent/venv/bin/python",
    )


def _bridge(actual: str = TRUSTED) -> desktop_api.DesktopApi:
    """构造带可信 origin 的 DesktopApi。"""
    return desktop_api.DesktopApi(
        _config(),
        allowed_origin=TRUSTED,
        origin_provider=lambda: actual,
    )


def test_copy_rejects_non_mnt_source() -> None:
    """非 /mnt 源路径被拒绝。"""
    result = _bridge().copy_to_wsl("/home/me/proj")
    assert result["ok"] is False
    assert "/mnt" in result["error"]


def test_copy_rejects_illegal_names() -> None:
    """非法目标名（越界/空格/超长）被拒绝。"""
    bridge = _bridge()
    for name in ("../x", "a b", "x" * 65):
        result = bridge.copy_to_wsl("/mnt/d/proj", name)
        assert result["ok"] is False


def test_open_in_vscode_builds_wsl_remote_command(monkeypatch) -> None:
    """用 wsl+发行版参数构造 VS Code 远程命令。"""
    calls: list[list[str]] = []

    class FakePopen:
        """记录启动命令的假 Popen。"""
        def __init__(self, args, **kwargs) -> None:
            """记录传入的命令参数。"""
            calls.append(list(args))

    monkeypatch.setattr(desktop_api.shutil, "which", lambda name: "code")
    monkeypatch.setattr(desktop_api.subprocess, "Popen", FakePopen)

    result = _bridge().open_in_vscode("/home/agent/proj")
    assert result["ok"] is True
    assert calls == [
        ["code", "--remote", "wsl+CodingAgent", "/home/agent/proj"]
    ]
    assert _bridge().open_in_vscode("relative")["ok"] is False


def test_host_editor_and_reveal_respect_workspace(monkeypatch, tmp_path) -> None:
    """宿主侧打开/定位限定在工作区内。"""
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "a.py"
    target.write_text("print(1)", encoding="utf-8")
    calls: list[list[str]] = []

    class FakePopen:
        """记录启动命令的假 Popen。"""
        def __init__(self, args, **kwargs) -> None:
            """记录传入的命令参数。"""
            calls.append(list(args))

    monkeypatch.setattr(desktop_api.shutil, "which", lambda name: "code")
    monkeypatch.setattr(desktop_api.subprocess, "Popen", FakePopen)
    bridge = _bridge()

    opened = bridge.open_host_in_vscode(str(root), "a.py")
    assert opened["ok"] is True
    assert calls[-1] == ["code", str(target)]

    assert bridge.open_host_in_vscode(str(root), "../etc/passwd")["ok"] is False
    assert bridge.open_host_in_vscode(str(root), "missing.py")["ok"] is False
    assert bridge.open_host_in_vscode(str(root), str(target))["ok"] is False

    revealed = bridge.reveal_in_explorer(str(root), "a.py")
    assert revealed["ok"] is True
    assert calls[-1][0] in {"explorer.exe", "open", "xdg-open"}


def test_copy_runs_cp_without_shell_and_reports_done(monkeypatch) -> None:
    """复制用 argv 调 cp（不经 shell）并回报完成。"""
    calls: list[list[str]] = []

    class ImmediateThread:
        """同步执行目标函数的假线程，避免异步等待。"""
        def __init__(self, target, **kwargs) -> None:
            """保存待执行的目标函数。"""
            self._target = target

        def start(self) -> None:
            """立即同步执行目标函数。"""
            self._target()

    def fake_run(distro: str, script: str, **kwargs):
        """模拟 WSL 执行并返回预置 stdout。"""
        return subprocess.CompletedProcess(
            args=["wsl.exe"], returncode=0, stdout=b"SRC\n", stderr=b""
        )

    def fake_subprocess_run(args, **kwargs):
        """记录 argv 并返回成功的 CompletedProcess。"""
        calls.append(list(args))
        return subprocess.CompletedProcess(args=args, returncode=0)

    monkeypatch.setattr(desktop_api, "home", lambda distro: "/home/agent")
    monkeypatch.setattr(desktop_api, "run", fake_run)
    monkeypatch.setattr(desktop_api.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(desktop_api.threading, "Thread", ImmediateThread)

    bridge = _bridge()
    result = bridge.copy_to_wsl("/mnt/d/proj", "proj")
    assert result["ok"] is True
    assert result["target"] == "/home/agent/.coding-agent/workspaces/proj"
    assert calls == [
        [
            "wsl.exe",
            "-d",
            "CodingAgent",
            "--",
            "cp",
            "-a",
            "--",
            "/mnt/d/proj",
            "/home/agent/.coding-agent/workspaces/proj",
        ]
    ]
    status = bridge.copy_status(result["job_id"])
    assert status["state"] == "done"


def test_copy_refuses_existing_target(monkeypatch) -> None:
    """目标已存在时拒绝复制。"""
    monkeypatch.setattr(desktop_api, "home", lambda distro: "/home/agent")
    monkeypatch.setattr(
        desktop_api,
        "run",
        lambda distro, script, **kwargs: subprocess.CompletedProcess(
            args=["wsl.exe"], returncode=0, stdout=b"SRC\nDEST\n", stderr=b""
        ),
    )
    result = _bridge().copy_to_wsl("/mnt/d/proj", "proj")
    assert result["ok"] is False
    assert "已存在" in result["error"]


def test_bridge_rejects_untrusted_or_unknown_origin() -> None:
    """非可信/无法证明的 origin 一律 fail closed。"""
    evil = _bridge("https://evil.example.com")
    assert evil.copy_to_wsl("/mnt/d/proj", "proj")["ok"] is False
    assert "来源" in evil.open_url("https://example.com")["error"]
    assert evil.pick_folder() == ""
    assert evil.copy_status("job")["state"] == "denied"

    # 没有可证明的当前 origin（测试环境无 webview）时必须 fail closed。
    no_origin = desktop_api.DesktopApi(
        _config(), allowed_origin=TRUSTED
    )
    assert no_origin.open_in_vscode("/home/agent/proj")["ok"] is False


def test_bridge_denial_is_logged(caplog) -> None:
    """拒绝访问时记录告警日志。"""
    evil = _bridge("https://evil.example.com")
    with caplog.at_level(logging.WARNING):
        evil.open_url("https://example.com")
    assert "桌面桥拒绝" in caplog.text
    assert "https://evil.example.com" in caplog.text


def test_bridge_rejects_non_loopback_allowed_origin() -> None:
    """allowed_origin 非 loopback 时拒绝。"""
    remote = desktop_api.DesktopApi(
        _config(),
        allowed_origin="https://app.example.com",
        origin_provider=lambda: "https://app.example.com",
    )
    assert remote.open_url("https://example.com")["ok"] is False


def test_origin_helpers_normalize_and_validate() -> None:
    """origin 解析归一化并识别 loopback。"""
    assert (
        desktop_api.origin_of("http://127.0.0.1:8780/#token=x")
        == "http://127.0.0.1:8780"
    )
    assert desktop_api.origin_of("javascript:alert(1)") == ""
    assert desktop_api.is_loopback_origin("http://127.0.0.1:8780")
    assert desktop_api.is_loopback_origin("http://localhost:8780")
    assert not desktop_api.is_loopback_origin("https://example.com")


def test_pick_folder_marshals_dialog_to_ui_thread(monkeypatch) -> None:
    """选目录对话框被调度到 UI 线程并转为 /mnt 路径。"""
    called: list[str] = []

    class _Native:
        """模拟需要 Invoke 转到 UI 线程的 native 对象。"""
        InvokeRequired = True

        def Invoke(self, action) -> None:
            """记录并立即执行被调度的动作。"""
            called.append("invoke")
            action()

    class _Window:
        """模拟 webview 窗口，返回固定的目录选择结果。"""
        native = _Native()

        def create_file_dialog(self, dialog_type):
            """返回预置的 Windows 目录路径。"""
            assert dialog_type == 10
            return ("C:\\work",)

    fake_webview = types.SimpleNamespace(
        windows=[_Window()],
        FileDialog=types.SimpleNamespace(FOLDER=10),
    )
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setitem(sys.modules, "clr", types.ModuleType("clr"))
    fake_system = types.ModuleType("System")
    fake_system.Action = lambda function: function
    monkeypatch.setitem(sys.modules, "System", fake_system)

    assert _bridge().pick_folder() == "/mnt/c/work"
    assert called == ["invoke"]


@pytest.mark.skipif(os.name != "nt", reason="原生拖动仅 Windows")
def test_window_start_drag_uses_native_caption(monkeypatch) -> None:
    """窗口拖动通过原生 caption 消息实现。"""
    import ctypes

    events: list[object] = []

    class _User32:
        """记录原生拖动消息的 user32 桩。"""
        def ReleaseCapture(self) -> None:
            """记录释放捕获调用。"""
            events.append("release")

        def SendMessageW(self, hwnd, message, wparam, lparam) -> None:
            """记录发送的窗口消息参数。"""
            events.append((hwnd, message, wparam, lparam))

    class _Handle:
        """模拟窗口句柄，返回固定句柄值。"""
        def ToInt64(self) -> int:
            """返回固定句柄整数。"""
            return 42

    invoked: list[str] = []

    class _Native:
        """模拟需转到 UI 线程并携带句柄的 native 对象。"""
        Handle = _Handle()
        InvokeRequired = True

        def Invoke(self, action) -> None:
            """记录并立即执行被调度的动作。"""
            invoked.append("ui")
            action()

    window = types.SimpleNamespace(native=_Native())
    monkeypatch.setattr(desktop_api, "_active_window", lambda: window)
    monkeypatch.setattr(
        ctypes, "windll", types.SimpleNamespace(user32=_User32())
    )
    monkeypatch.setitem(sys.modules, "clr", types.ModuleType("clr"))
    fake_system = types.ModuleType("System")
    fake_system.Action = lambda function: function
    monkeypatch.setitem(sys.modules, "System", fake_system)

    assert _bridge().window_start_drag() == {"ok": True}
    assert invoked == ["ui"]
    assert events[0] == "release"
    assert events[1] == (42, 0x00A1, 0x0002, 0)


def test_window_start_drag_without_window(monkeypatch) -> None:
    """无活动窗口时拖动返回失败。"""
    monkeypatch.setattr(desktop_api, "_active_window", lambda: None)
    if os.name != "nt":
        pytest.skip("该分支只在 Windows 生效")
    result = _bridge().window_start_drag()
    assert result["ok"] is False
