"""Phase 5：诊断包、更新检查与崩溃看门狗。"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime

from ubismart.desktop import diagnostics, update
from ubismart.desktop.config import LauncherConfig
from ubismart.desktop.watchdog import supervise


def test_sanitize_redacts_common_secret_shapes() -> None:
    """常见密钥形态（api_key、Bearer、token）都被替换成 [redacted]。"""
    text = (
        "api_key=sk-abcdefgh12345678\n"
        "Authorization: Bearer abcdefghijklmnop\n"
        "token: supersecretvalue\n"
    )
    clean = diagnostics.sanitize(text)
    assert "sk-abcdefgh" not in clean
    assert "abcdefghijklmnop" not in clean
    assert "supersecretvalue" not in clean
    assert "[redacted]" in clean


def test_collect_diagnostics_writes_redacted_zip(
    tmp_path, monkeypatch
) -> None:
    """诊断包文件名带时间戳，包含约定的条目，且所有文本都经过脱敏。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    config = LauncherConfig(
        distro="CodingAgent",
        workspace="/home/agent/ws",
        python="/opt/coding-agent/venv/bin/python",
    )
    config.save()
    logs = tmp_path / "CodingAgent" / "logs"
    logs.mkdir(parents=True)
    (logs / "launcher.log").write_text(
        "starting with Bearer abcdefghijklmnop\n", encoding="utf-8"
    )
    (logs / "server.log").write_text(
        "key=sk-abcdefgh12345678\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        diagnostics, "_wsl_info", lambda cfg: "wsl text sk-abcdefgh12345678"
    )

    path = diagnostics.collect_diagnostics(
        config, now=datetime(2026, 10, 24, 8, 0, 0)
    )
    assert path.name == "UBISmart-diagnostics-20261024-080000.zip"
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        assert {
            "summary.json",
            "launcher.json",
            "logs/launcher.log",
            "logs/server.log",
            "wsl.txt",
            "README.txt",
        } <= names
        summary = json.loads(archive.read("summary.json"))
        assert summary["config"]["distro"] == "CodingAgent"
        for name in names:
            data = archive.read(name).decode("utf-8")
            assert "sk-abcdefgh" not in data
            assert "abcdefghijklmnop" not in data


class _Response:
    """模拟 urllib 响应：支持上下文管理与 read，直接返回预置 JSON。"""

    def __init__(self, payload: dict) -> None:
        """保存预置 JSON 载荷。"""
        self.payload = payload

    def __enter__(self):
        """进入上下文返回自身，模拟响应对象。"""
        return self

    def __exit__(self, *args):
        """退出上下文不抑制异常。"""
        return False

    def read(self, limit: int = 0) -> bytes:
        """把预置载荷编码为 JSON 字节返回。"""
        return json.dumps(self.payload).encode("utf-8")


def test_update_check_compares_versions(monkeypatch) -> None:
    """远端版本更高时报告有更新；相同版本无更新；非 https 清单被拒。"""
    monkeypatch.setattr(
        update.urllib.request,
        "urlopen",
        lambda request, timeout: _Response(
            {
                "version": "0.2.0",
                "download_url": "https://example.com/setup.exe",
                "sha256": "abc",
                "notes": "fix",
            }
        ),
    )
    result = update.check_update("0.1.0", "https://example.com/latest.json")
    assert result["ok"] is True
    assert result["available"] is True
    assert result["latest"] == "0.2.0"
    assert result["download_url"].endswith("setup.exe")

    same = update.check_update("0.2.0", "https://example.com/latest.json")
    assert same["available"] is False

    bad = update.check_update("0.1.0", "ftp://example.com/latest.json")
    assert bad["ok"] is False


def test_update_check_rejects_bad_manifest(monkeypatch) -> None:
    """清单缺少合法版本号时返回 ok=False，不尝试解析更新。"""
    monkeypatch.setattr(
        update.urllib.request,
        "urlopen",
        lambda request, timeout: _Response({"version": "nope"}),
    )
    result = update.check_update("0.1.0", "https://example.com/latest.json")
    assert result["ok"] is False


class _Proc:
    """模拟子进程：poll 返回预设的退出码（None 表示仍在运行）。"""

    def __init__(self, code: int | None) -> None:
        """保存预设退出码（None 表示仍在运行）。"""
        self.code = code

    def poll(self):
        """返回预设退出码，供看门狗判断存活。"""
        return self.code


class _Server:
    """持有假子进程的服务器替身，供看门狗探测存活。"""

    def __init__(self, code: int | None) -> None:
        """用给定退出码构造假子进程。"""
        self.proc = _Proc(code)


class _Event:
    """模拟 threading.Event：用布尔值代替真实信号。"""

    def __init__(self, stopped: bool = False) -> None:
        """初始化停止标志。"""
        self.stopped = stopped

    def is_set(self) -> bool:
        """返回当前停止状态。"""
        return self.stopped

    def wait(self, timeout: float) -> bool:
        """忽略超时，直接返回停止状态。"""
        return self.stopped


def test_watchdog_restarts_after_crash() -> None:
    """崩溃后看门狗重试重启：首次失败、第二次成功，成功后触发 on_restart。"""
    event = _Event()
    calls: list[int] = []
    restored: list[_Server] = []

    def restart():
        """首次重启抛错、第二次成功返回存活服务，用于验证重试。"""
        calls.append(len(calls))
        if len(calls) == 1:
            raise RuntimeError("first attempt fails")
        return _Server(None)

    def on_restart(server) -> None:
        """记录重启后的服务并置位停止事件。"""
        restored.append(server)
        event.stopped = True

    result = supervise(
        _Server(1),
        restart,
        on_restart,
        event,
        poll_interval=0,
        backoff=(0, 0),
        sleep=lambda seconds: None,
    )
    assert result == "stopped"
    assert len(calls) == 2
    assert len(restored) == 1


def test_watchdog_reports_failure_after_attempts() -> None:
    """重试用尽仍失败时返回 failed，且调用次数等于退避策略长度。"""
    event = _Event()
    calls: list[int] = []

    def restart():
        """恒定失败的重启桩，用于验证退避耗尽。"""
        calls.append(len(calls))
        raise RuntimeError("always")

    result = supervise(
        _Server(1),
        restart,
        lambda server: None,
        event,
        poll_interval=0,
        backoff=(0, 0),
        sleep=lambda seconds: None,
    )
    assert result == "failed"
    assert len(calls) == 2


def test_watchdog_does_nothing_after_stop() -> None:
    """停止事件已置位时立即返回 stopped，不再尝试重启。"""
    calls: list[int] = []
    result = supervise(
        _Server(1),
        lambda: calls.append(1),
        lambda server: None,
        _Event(stopped=True),
        poll_interval=0,
        sleep=lambda seconds: None,
    )
    assert result == "stopped"
    assert calls == []
