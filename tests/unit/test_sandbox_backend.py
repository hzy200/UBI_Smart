"""SandboxExecutionBackend：把 WSL 沙箱包装成 A4 执行后端。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from ubismart.execution.sandbox_backend import SandboxExecutionBackend
from ubismart.sandbox.wsl_exec import ExecResult


@dataclass
class _Stat:
    """假 stat 结果。"""

    path: str
    exists: bool
    is_file: bool
    size: int


@dataclass
class _Restore:
    """假快照恢复结果。"""

    ok: bool
    message: str


class _FakeSandbox:
    """记录式假沙箱：记录命令与 cwd，返回固定成功结果。"""

    def __init__(self) -> None:
        """初始化调用记录与关闭标志。"""
        self.calls: list[tuple[str, str | None]] = []
        self.closed = False

    def run(self, command: str, *, cwd: str | None = None, **kwargs: Any) -> Any:
        """记录命令与 cwd 并返回固定成功结果。"""
        self.calls.append((command, cwd))
        return ExecResult(
            command=command,
            exit_code=0,
            stdout="out",
            stderr="",
            duration_ms=1,
        )

    def close(self) -> None:
        """标记沙箱已关闭。"""
        self.closed = True


class _FakeFs:
    """记录写入的假文件系统，读/列/stat 返回带参数的固定值。"""

    def __init__(self) -> None:
        """初始化写入记录列表。"""
        self.writes: list[tuple[str, bytes]] = []

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """返回带路径与上限的固定读结果。"""
        return f"read:{path}:{max_bytes}"

    def write_bytes(self, path: str, data: bytes) -> int:
        """记录写入内容并返回字节数。"""
        self.writes.append((path, data))
        return len(data)

    def list_dir(
        self, path: str, *, max_depth: int = 1, limit: int = 200
    ) -> list[tuple[str, str]]:
        """返回带参数的固定目录项。"""
        return [(path, f"d{max_depth}:{limit}")]

    def lexical(self, path: str) -> str:
        """返回带路径前缀的词法路径。"""
        return f"lex:{path}"

    def stat(self, path: str) -> _Stat:
        """返回存在且为文件的固定 stat。"""
        return _Stat(path=path, exists=True, is_file=True, size=3)


class _FakeSnapshots:
    """假快照存储：可控制 find 是否命中，记录保存调用。"""

    def __init__(self, found: bool = True) -> None:
        """保存查找命中标志并初始化保存记录。"""
        self.found = found
        self.saved: list[tuple[str, str, bool]] = []

    def save(self, path: str, content: str, *, existed: bool = True) -> str:
        """记录保存内容并返回快照 id。"""
        self.saved.append((path, content, existed))
        return "snap-1"

    def find(self, snapshot_id: str, path: str | None = None) -> Any:
        """按命中标志返回快照或 None。"""
        if not self.found:
            return None
        return {"id": snapshot_id, "path": path}

    def restore(self, entry: Any) -> _Restore:
        """返回恢复成功及消息。"""
        return _Restore(ok=True, message=f"restored {entry['id']}")


def _backend(tmp_path, *, found: bool = True) -> tuple[SandboxExecutionBackend, _FakeSandbox]:
    """构造注入了假 fs/snapshots 的沙箱后端。"""
    sandbox = _FakeSandbox()
    backend = SandboxExecutionBackend(sandbox, "/ws")
    backend.fs = _FakeFs()  # type: ignore[assignment]
    backend.snapshots = _FakeSnapshots(found=found)  # type: ignore[assignment]
    return backend, sandbox


def test_capabilities_advertise_the_sandbox_surface(tmp_path) -> None:
    """能力描述带上后端名、工作区、git/snapshot 支持与操作列表。"""
    backend, _ = _backend(tmp_path)
    caps = backend.capabilities()
    assert caps["backend"] == "_FakeSandbox"
    assert caps["workspace"] == "/ws"
    assert caps["git"] is True and caps["snapshot"] is True
    assert "patch_apply" in caps["operations"]


def test_run_and_run_raw_forward_all_arguments(tmp_path) -> None:
    """run 与 run_raw 都把命令与 cwd 原样转发给沙箱。"""
    backend, sandbox = _backend(tmp_path)
    backend.run("echo hi", cwd="/a", timeout=3, capture_limit=9)
    backend.run_raw("echo raw", cwd="/b", timeout=4, capture_limit=10)
    assert sandbox.calls == [("echo hi", "/a"), ("echo raw", "/b")]


def test_fs_delegates_to_sandbox_fs(tmp_path) -> None:
    """读/写/列/stat 都委托给沙箱 fs，stat 结果整理成普通 dict。"""
    backend, _ = _backend(tmp_path)
    assert backend.read_text("a.py", max_bytes=12) == "read:a.py:12"
    assert backend.write_bytes("a.py", b"abc") == 3
    assert backend.list_dir("src", max_depth=2, limit=5) == [("src", "d2:5")]
    stat = backend.stat("a.py")
    assert stat == {"path": "lex:a.py", "exists": True, "is_file": True, "size": 3}


def test_git_quotes_arguments_and_uses_workspace_by_default(tmp_path) -> None:
    """git 子命令参数做 shell 转义，默认在 workspace 下执行。"""
    backend, sandbox = _backend(tmp_path)
    backend.git(["apply", "/ws/a b.patch"])
    assert sandbox.calls == [
        ("git -C /ws apply '/ws/a b.patch'", "/ws")
    ]
    backend.git(["status"], cwd="/other")
    assert sandbox.calls[-1] == ("git -C /other status", "/other")


def test_apply_patch_builds_check_and_apply_commands(tmp_path) -> None:
    """check=True 时先 --check 预演，否则直接 apply。"""
    backend, sandbox = _backend(tmp_path)
    backend.apply_patch("/ws/t.patch", root="/ws", check=True)
    backend.apply_patch("/ws/t.patch", root="/ws")
    commands = [command for command, _ in sandbox.calls]
    assert commands[0].endswith("apply --check /ws/t.patch")
    assert commands[1].endswith("apply /ws/t.patch")


def test_snapshot_and_restore_delegate(tmp_path) -> None:
    """快照保存委托给 store 并返回 id；恢复返回 store 的结果。"""
    backend, _ = _backend(tmp_path)
    assert backend.snapshot("a.py", "old", existed=True) == "snap-1"
    restored = backend.restore("snap-1", "a.py")
    assert restored == {"ok": True, "message": "restored snap-1"}


def test_restore_missing_snapshot_raises(tmp_path) -> None:
    """快照不存在时恢复抛 ValueError，而不是静默成功。"""
    backend, _ = _backend(tmp_path, found=False)
    with pytest.raises(ValueError, match="快照不存在"):
        backend.restore("missing")


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("create", ("git -C /ws worktree add -b feature /ws/wt HEAD", "/ws")),
        ("remove", ("git -C /ws worktree remove --force /ws/wt", "/ws")),
        ("list", ("git -C /ws worktree list --porcelain", "/ws")),
    ],
)
def test_worktree_actions(tmp_path, action, expected) -> None:
    """create/remove/list 三种 worktree 动作生成对应 git 命令。"""
    backend, sandbox = _backend(tmp_path)
    backend.worktree(action, path="/ws/wt", branch="feature")
    assert sandbox.calls[-1] == expected


def test_worktree_unknown_action_raises(tmp_path) -> None:
    """未知 worktree 动作抛 ValueError。"""
    backend, _ = _backend(tmp_path)
    with pytest.raises(ValueError, match="未知 worktree action"):
        backend.worktree("merge", path="/ws/wt")


def test_close_calls_sandbox_close_when_present(tmp_path) -> None:
    """close 会转发给沙箱的 close（若存在）。"""
    backend, sandbox = _backend(tmp_path)
    backend.close()
    assert sandbox.closed is True


def test_close_tolerates_missing_close(tmp_path) -> None:
    """沙箱没有 close 方法时 close 不抛异常。"""
    class _NoClose:
        """不提供 close 的沙箱桩，用于验证关闭容错。"""
        def run(self, command: str, **kwargs: Any) -> Any:
            """空执行，返回 None。"""
            return None

    backend = SandboxExecutionBackend(_NoClose(), "/ws")  # type: ignore[arg-type]
    backend.close()  # 不抛异常即可
