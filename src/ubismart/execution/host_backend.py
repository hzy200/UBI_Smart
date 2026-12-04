"""A4 的 host 后端：把 ExecutionService 的请求映射成 A2L typed op。

Phase 1 只开放只读；写/执行/快照/Git 一律拒绝。真正的异步 A2L 客户端
由同步 caller 适配后注入，避免把 asyncio 事件循环带进工具层。
"""

from __future__ import annotations

import base64
import os
from typing import Any, Protocol

from ubismart.execution.contracts import ExecutionError
from ubismart.execution.host_file_access import (
    CHUNK_BYTES,
    HostFileAccess,
)


class HostCallError(RuntimeError):
    """A2L typed op 失败；`code` 对应协议错误码（如 OP_DENIED）。"""

    def __init__(self, code: str, message: str = "") -> None:
        """保存协议错误码与消息。"""
        super().__init__(message or code)
        self.code = code
        self.message = message


class HostCaller(Protocol):
    """A2L 调用通道的同步适配器。

    真正的异步客户端由外层转成同步 caller 再注入，避免把 asyncio 事件循环
    带进工具层。`workspace`/`grant_id` 只是引用，绝对路径与 grant scope 都
    留在 A2L 一侧。
    """

    def call(
        self,
        kind: str,
        *,
        workspace: dict[str, Any],
        payload: dict[str, Any],
        grant_id: str = "",
    ) -> dict[str, Any]:
        """发送一次 typed op 并返回响应字典；未知 op 由 A2L fail-closed。"""
        ...


def _relative_path(path: str) -> str:
    """校验并规整为 host 工作区相对路径。

    绝对路径（POSIX `/`、Windows 盘符）与含 `..` 的路径一律拒绝：host 的
    绝对路径映射只存在于 A2L 本地，服务端不应解析或转发它们。
    """
    text = str(path or ".").strip().replace("\\", "/")
    if text.startswith("/") or os.path.isabs(text) or (
        len(text) > 1 and text[1] == ":"
    ):
        raise ExecutionError(
            "host 工作区只接受相对路径；绝对路径只在 A2L 内解析"
        )
    if ".." in [part for part in text.split("/") if part]:
        raise ExecutionError("host 工作区不允许 .. 路径")
    return text or "."


class HostExecutionBackend:
    """A4 的 host 后端：把执行请求翻译成 A2L typed op。

    Phase 1 只开放只读与受控写；`run`/`git`/`worktree` 等任意 shell 或
    Phase 1 未启用的操作直接抛 `ExecutionError`。真正的路径 realpath、
    grant 与 ZX（绝对禁止根）判定都在 A2L，本类只做词法前置检查。
    """

    def __init__(
        self,
        caller: HostCaller,
        *,
        workspace_id: str,
        root_handle: str,
        grant_id: str = "",
    ) -> None:
        """绑定一个 host 工作区引用；不持有绝对路径，只持有 `root_handle`。"""
        self.caller = caller
        self.workspace_id = str(workspace_id)
        self.root_handle = str(root_handle)
        self.grant_id = str(grant_id)
        self.workspace = {
            "workspace_id": self.workspace_id,
            "kind": "host",
            "root_handle": self.root_handle,
        }
        self.access = HostFileAccess(
            caller,
            workspace_id=self.workspace_id,
            root_handle=self.root_handle,
            grant_id=self.grant_id,
        )

    def capabilities(self) -> dict[str, Any]:
        """声明 host 后端能力；`shell=False`，exec 只经 AppContainer。"""
        return {
            "backend": "host",
            "target": "host",
            "workspace": self.workspace_id,
            "shell": False,
            "operations": [
                "read_file",
                "write_file",
                "list_dir",
                "stat",
                "snapshot",
                "restore",
                "exec",
            ],
            "phase": 2,
            "read_only": False,
            "exec": "appcontainer",
        }

    def _call(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """统一 typed op 调用：把 A2L 错误码归一成 ExecutionError。"""
        try:
            data = self.caller.call(
                kind,
                workspace=self.workspace,
                payload=payload,
                grant_id=self.grant_id,
            )
        except HostCallError as exc:
            raise ExecutionError(f"{exc.code}: {exc.message}") from exc
        except Exception as exc:
            # 其他异常若带 `.code` 也视为协议错误；否则原样抛出以暴露缺陷。
            code = str(getattr(exc, "code", "") or "")
            if code:
                raise ExecutionError(f"{code}: {exc}") from exc
            raise
        return dict(data or {})

    def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        capture_limit: int | None = None,
    ) -> Any:
        """拒绝任意 shell：host 侧执行必须经已注册工具链的 `exec_argv`。"""
        raise ExecutionError(
            "host 不接受任意 shell；请使用已注册工具链的 host.exec"
        )

    def exec_argv(
        self,
        *,
        toolchain: str,
        argv: list[str],
        cwd: str = ".",
        timeout_s: float = 60.0,
        capture_limit: int = 200_000,
    ) -> dict[str, Any]:
        """经 A2L 在 AppContainer 内执行已注册工具链的 argv（不经 shell）。"""
        return self._call(
            "host.exec",
            {
                "toolchain": str(toolchain),
                "argv": [str(item) for item in argv],
                "cwd": _relative_path(cwd),
                "timeout_s": float(timeout_s),
                "capture_limit": int(capture_limit),
            },
        )

    def install_request(
        self,
        *,
        manager: str,
        command: str,
        url: str = "",
        requires_admin: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """提交一次 L4 安装请求；仅登记，永不自动执行，需本地确认。"""
        return self._call(
            "host.install",
            {
                "manager": str(manager),
                "command": str(command),
                "url": str(url),
                "requires_admin": bool(requires_admin),
                "reason": str(reason),
            },
        )

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """读取 host 文本文件；分块协议与大小上限由 `HostFileAccess` 负责。"""
        return self.access.read_text(
            _relative_path(path), max_bytes=int(max_bytes)
        )

    def list_dir(
        self, path: str, *, max_depth: int = 1, limit: int = 200
    ) -> list[tuple[str, str]]:
        """单层列目录；Phase 1 不支持递归，避免一次 RPC 拉取整棵树。"""
        if int(max_depth) != 1:
            raise ExecutionError("Phase 1 host.list_dir 只支持单层")
        data = self._call(
            "host.list_dir",
            {"path": _relative_path(path), "limit": int(limit)},
        )
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise ExecutionError("host.list_dir 返回格式错误")
        return [
            (str(item.get("kind") or ""), str(item.get("path") or ""))
            for item in entries
            if isinstance(item, dict)
        ]

    def stat(self, path: str) -> dict[str, Any]:
        """返回路径状态字典（exists/is_file/size 等）。"""
        return self._call("host.stat", {"path": _relative_path(path)})

    def write_bytes(self, path: str, data: bytes) -> int:
        """分块上传写入 host 文件；任一块失败则 abort，避免半截文件。"""
        relative = _relative_path(path)
        upload = self._call("host.write_begin", {"path": relative})
        upload_id = str(upload.get("upload_id") or "")
        if not upload_id:
            raise ExecutionError("host.write_begin 未返回 upload_id")
        try:
            for offset in range(0, len(data), CHUNK_BYTES):
                chunk = data[offset : offset + CHUNK_BYTES]
                self._call(
                    "host.write_chunk",
                    {
                        "upload_id": upload_id,
                        "offset": offset,
                        "data_b64": base64.b64encode(chunk).decode("ascii"),
                    },
                )
            result = self._call(
                "host.write_commit", {"upload_id": upload_id}
            )
        except Exception:
            try:
                self._call(
                    "host.write_abort", {"upload_id": upload_id}
                )
            except Exception:  # noqa: BLE001
                pass
            raise
        return int(result.get("bytes") or len(data))

    def git(self, args: list[str], *, cwd: str | None = None) -> Any:
        """Phase 1 未启用 host git；显式拒绝而不是静默降级。"""
        raise ExecutionError("OP_NOT_ENABLED_IN_PHASE1: host.git")

    def apply_patch(
        self, patch_path: str, *, root: str, check: bool = False
    ) -> Any:
        """Phase 1 未启用 host 补丁应用。"""
        raise ExecutionError("OP_NOT_ENABLED_IN_PHASE1: host.patch_apply")

    def snapshot(
        self, path: str, content: str, *, existed: bool = True
    ) -> str:
        """请求 A2L 在工作区外对目标留快照，返回快照 id。

        `content` 不入参：快照内容由 A2L 直接从工作区读取，避免服务端
        携带的工作区字节与真实落盘内容不一致。
        """
        data = self._call(
            "host.snapshot_save", {"path": _relative_path(path)}
        )
        return str(data.get("snapshot_id") or "")

    def restore(self, snapshot_id: str, path: str | None = None) -> Any:
        """按快照 id 恢复；恢复前 A2L 会再留一份 undo 快照。"""
        payload: dict[str, Any] = {"snapshot_id": str(snapshot_id)}
        if path:
            payload["path"] = _relative_path(path)
        return self._call("host.restore", payload)

    def worktree(
        self,
        action: str,
        *,
        path: str,
        branch: str = "",
        base: str = "HEAD",
    ) -> Any:
        """Phase 1 未启用 host worktree。"""
        raise ExecutionError("OP_NOT_ENABLED_IN_PHASE1: host.worktree")

    def close(self) -> None:
        """关闭底层调用通道（若支持 `close`）；用于释放连接资源。"""
        close = getattr(self.caller, "close", None)
        if callable(close):
            close()
