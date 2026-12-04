"""把现有 WSL/Linux 沙箱包装成 ExecutionBackend。"""

from __future__ import annotations

import shlex
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ubismart.sandbox.fs import SandboxFs
from ubismart.sandbox.snapshots import SnapshotStore


class SandboxExecutionBackend:
    """现有 WSL/Linux 沙箱的 A4 适配器。

    与 host 后端相比，它允许多得多的能力：任意 shell、git、快照、worktree
    与补丁应用。安全边界依赖沙箱内非 root、bwrap/ulimit 等既有防线，本类
    只做契约映射，不做审批。
    """

    def __init__(
        self,
        sandbox: Any,
        workspace: str,
        *,
        manifest_root: str | Path | None = None,
    ) -> None:
        """包装沙箱实例；文件与快照操作复用其上的 `SandboxFs`/`SnapshotStore`。"""
        self.sandbox = sandbox
        self.workspace = str(workspace)
        self.fs = SandboxFs(sandbox, self.workspace)
        self.snapshots = SnapshotStore(
            sandbox,
            self.fs,
            self.workspace,
            manifest_root=manifest_root,
        )

    def capabilities(self) -> dict[str, Any]:
        """声明 sandbox 后端能力：shell/git/快照/worktree 全开。"""
        return {
            "backend": type(self.sandbox).__name__,
            "workspace": self.workspace,
            "shell": "bash",
            "operations": [
                "run",
                "read_file",
                "write_file",
                "list_dir",
                "stat",
                "git",
                "snapshot",
                "restore",
                "worktree_create",
                "worktree_remove",
                "patch_apply",
            ],
            "git": True,
            "snapshot": True,
            "worktree": True,
        }

    def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        capture_limit: int | None = None,
    ) -> Any:
        """在沙箱内执行命令，原样返回底层 `ExecResult`。"""
        return self.sandbox.run(
            command,
            cwd=cwd,
            timeout=timeout,
            capture_limit=capture_limit,
        )

    def run_raw(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        capture_limit: int | None = None,
    ) -> Any:
        """跳过执行契约、直接跑命令；仅供没有 op_id 的旧工具兼容路径。"""
        return self.sandbox.run(
            command,
            cwd=cwd,
            timeout=timeout,
            capture_limit=capture_limit,
        )

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """读取沙箱内文本，大小上限由 `SandboxFs` 在读取前强制。"""
        return self.fs.read_text(path, max_bytes=max_bytes)

    def write_bytes(self, path: str, data: bytes) -> int:
        """写入沙箱内字节并返回长度；快照/原子性由工具层配合完成。"""
        return self.fs.write_bytes(path, data)

    def list_dir(
        self, path: str, *, max_depth: int = 1, limit: int = 200
    ) -> list[tuple[str, str]]:
        """列出沙箱目录，返回 `(kind, path)` 元组。"""
        return self.fs.list_dir(path, max_depth=max_depth, limit=limit)

    def stat(self, path: str) -> Any:
        """返回字典化的 `FileStat`；先经 `lexical` 做词法路径校验。"""
        return asdict(self.fs.stat(self.fs.lexical(path)))

    def git(self, args: list[str], *, cwd: str | None = None) -> Any:
        """以参数化构造执行 git，逐参数 `shlex.quote` 防注入。"""
        workdir = cwd or self.workspace
        command = (
            f"git -C {shlex.quote(workdir)} "
            + " ".join(shlex.quote(str(arg)) for arg in args)
        )
        return self.sandbox.run(command, cwd=workdir)

    def apply_patch(
        self, patch_path: str, *, root: str, check: bool = False
    ) -> Any:
        """执行 `git apply`；`check=True` 时只预演不落盘。"""
        args = ["apply"]
        if check:
            args.append("--check")
        args.append(patch_path)
        return self.git(args, cwd=root)

    def snapshot(
        self, path: str, content: str, *, existed: bool = True
    ) -> str:
        """写前留底并返回快照 id（写盘前调用，满足"先留底再改"）。"""
        return self.snapshots.save(
            path, content, existed=existed
        )

    def restore(self, snapshot_id: str, path: str | None = None) -> Any:
        """按快照 id 恢复；找不到快照时抛 ValueError 而非静默成功。"""
        entry = self.snapshots.find(snapshot_id, path)
        if entry is None:
            raise ValueError(f"快照不存在：{snapshot_id}")
        return asdict(self.snapshots.restore(entry))

    def worktree(
        self,
        action: str,
        *,
        path: str,
        branch: str = "",
        base: str = "HEAD",
    ) -> Any:
        """创建/移除/列出 git worktree；未知 action 抛 ValueError。"""
        if action == "create":
            args = ["worktree", "add"]
            if branch:
                args += ["-b", branch]
            args += [path, base]
        elif action == "remove":
            args = ["worktree", "remove", "--force", path]
        elif action == "list":
            args = ["worktree", "list", "--porcelain"]
        else:
            raise ValueError(f"未知 worktree action={action!r}")
        return self.git(args)

    def close(self) -> None:
        """关闭底层沙箱；用于释放 WSL 会话/线程池资源。"""
        close = getattr(self.sandbox, "close", None)
        if callable(close):
            close()
