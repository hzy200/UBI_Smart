"""文件访问抽象：让工具层不直接依赖 WSL 或宿主路径。

Phase 1 只接 `file_read` / `list_dir` / `find_files` 三个只读工具。
`SandboxFileAccess` 是现有 `SandboxFs` 的适配器；`HostFileAccess` 在
A2L 后端落地时实现同一协议，工具层不感知底层是 WSL 还是宿主。
"""

from __future__ import annotations

import fnmatch
import os
import posixpath
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class FileAccess(Protocol):
    """工具层需要的最小只读文件接口。

    路径语义由实现决定：模型侧统一使用工作区相对路径，绝对路径只在
    `SandboxFileAccess` / `HostFileAccess` 内部解析。
    """

    root: str

    def lexical(self, path: str) -> str:
        """把模型提供的路径做词法规整并校验在工作区内。

        这是路径守卫的第一道（词法）检查；真正的 realpath 校验由实现内
        的 fs/路径守卫负责，两道都要过才算安全。
        """
        ...

    def stat(self, path: str) -> Any:
        """返回路径状态对象（存在性、类型、大小等）。"""
        ...

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """读取 UTF-8 文本；超过 max_bytes 必须在读取前拒绝。"""
        ...

    def read_bytes(self, path: str, *, max_bytes: int) -> bytes:
        """读取原始字节；同样在读取前应用大小上限。"""
        ...

    def list_dir(
        self, path: str, *, max_depth: int = 1, limit: int = 200
    ) -> list[tuple[str, str]]:
        """列出目录，返回 `(kind, 相对路径)`，并把结果截断到 limit。"""
        ...

    def find_files(
        self,
        pattern: str,
        *,
        path: str | None = None,
        limit: int = 200,
    ) -> list[str]:
        """按 glob 模式查找文件，返回相对工作区根的 POSIX 路径。"""
        ...

    def relative_to_root(self, path: str) -> str:
        """把绝对/沙箱路径换算成相对工作区根的 POSIX 路径。

        路径落在工作区外时抛异常——模型不应看到越界路径。
        """
        ...


class SandboxFileAccess:
    """把现有 `SandboxFs` 适配成 `FileAccess`。

    `find_files` 用纯 Python 遍历，不启动 shell。Phase 1 不把它接到热路径；
    大仓库的性能优化留到后续（可换 ripgrep 或 A2L 原生遍历）。
    """

    def __init__(self, fs: Any, root: str) -> None:
        """包装一个 `SandboxFs` 实例；`root` 是工作区根（用于相对化）。"""
        self._fs = fs
        self.root = str(root)

    def lexical(self, path: str) -> str:
        """把路径做词法规整；委托给底层 `SandboxFs.lexical`。"""
        return self._fs.lexical(path)

    def stat(self, path: str) -> Any:
        """返回路径状态；委托给底层 `SandboxFs.stat`。"""
        return self._fs.stat(path)

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """读取文本，大小上限由底层 `SandboxFs` 在读取前强制。"""
        return self._fs.read_text(path, max_bytes=max_bytes)

    def read_bytes(self, path: str, *, max_bytes: int) -> bytes:
        """读取原始字节，大小上限由底层在读取前强制。"""
        return self._fs.read_bytes(path, max_bytes=max_bytes)

    def list_dir(
        self, path: str, *, max_depth: int = 1, limit: int = 200
    ) -> list[tuple[str, str]]:
        """目录列举，深度与条数上限透传给底层。"""
        return self._fs.list_dir(path, max_depth=max_depth, limit=limit)

    def relative_to_root(self, path: str) -> str:
        """把路径相对化到工作区根；越界（不在根前缀下）时抛 ValueError。"""
        root = os.path.normpath(self.root)
        target = os.path.normpath(str(path))
        if os.path.normcase(target) == os.path.normcase(root):
            return "."
        prefix = root + os.sep
        # 前缀比较用 normcase 兼容大小写不敏感的文件系统；这仍是词法判断，
        # 符号链接逃逸由底层 fs 的 realpath 检查兜底。
        if not os.path.normcase(target).startswith(
            os.path.normcase(prefix)
        ):
            raise ValueError(f"路径不在工作区内：{path}")
        return os.path.relpath(target, root).replace(os.sep, "/")

    def find_files(
        self,
        pattern: str,
        *,
        path: str | None = None,
        limit: int = 200,
    ) -> list[str]:
        """纯 Python 遍历工作区查找匹配文件，不启动 shell、不跟随符号链接。"""
        pattern = str(pattern or "").strip()
        if not pattern:
            return []
        cap = max(1, int(limit))
        start = self._fs.lexical(path or ".")
        found: list[str] = []
        # (目录的绝对/沙箱路径, 相对前缀, 深度)。不跟随符号链接，避免环。
        stack: list[tuple[str, str, int]] = [(start, "", 0)]
        while stack and len(found) < cap:
            current, prefix, depth = stack.pop()
            if depth >= 12:
                continue
            try:
                entries = self._fs.list_dir(
                    current, max_depth=1, limit=max(cap, 200)
                )
            except Exception:  # noqa: BLE001 - 不可读目录跳过，不中断查找
                continue
            for kind, rel in entries:
                rel_path = f"{prefix}/{rel}" if prefix else rel
                if kind == "d":
                    stack.append(
                        (posixpath.join(current, rel), rel_path, depth + 1)
                    )
                elif kind == "f":
                    name = rel.rsplit("/", 1)[-1]
                    if fnmatch.fnmatch(rel_path, pattern) or fnmatch.fnmatch(
                        name, pattern
                    ):
                        found.append(rel_path)
                        if len(found) >= cap:
                            break
        found.sort()
        return found[:cap]


# `LocalFileAccess`（宿主只读文件访问）已移到中立的 `workspace/local_access.py`：
# A2 的工作区只读路由需要它，但不应该因此依赖 A4 执行层。
