"""宿主本地目录的只读 FileAccess。

放在 `workspace/` 而不是 `execution/`：这是 A2/A3 共用的只读浏览能力，
A2 的工作区只读路由（文件树/预览）需要它，但不应该因此依赖 A4 执行层。
与 `SandboxFileAccess` 的差别只有底层实现；路径语义保持一致：
入参是工作区相对路径，解析后必须仍在 root 内。
"""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path
from typing import Any


class LocalFileAccess:
    """宿主本地目录的只读 FileAccess。

    用于没有 WSL 沙箱、也没有 A2L 回调的场景（脚本、单测、宿主侧文档解析）。
    """

    def __init__(self, root: str) -> None:
        """记录规范化（resolve）后的工作区根目录。"""
        self.root = str(Path(root).resolve())

    def _resolve(self, path: str) -> Path:
        """把相对路径解析为 root 内的真实路径。

        拒绝 NUL 与以 `/` 开头的路径；resolve 后必须仍在 root 内，否则抛
        `ValueError`（防止 `..` 与符号链接逃逸）。
        """
        text = str(path or "").replace("\\", "/").strip()
        if "\x00" in text or text.startswith("/"):
            raise ValueError("路径必须是工作区内的相对路径")
        candidate = Path(self.root, text).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"路径不在工作区内：{path}") from exc
        return candidate

    def lexical(self, path: str) -> str:
        """返回解析后的绝对路径字符串（已校验在 root 内）。"""
        return str(self._resolve(path))

    def stat(self, path: str) -> dict[str, Any]:
        """返回存在性、是否普通文件、大小与相对路径；异常降级为 exists=False。"""
        target = self._resolve(path)
        try:
            info = target.lstat()
        except OSError as exc:
            return {"exists": False, "is_file": False, "size": 0, "error": str(exc)}
        return {
            "exists": info.st_size >= 0,
            "is_file": target.is_file(),
            "size": info.st_size,
            "real_path": self.relative_to_root(str(target.resolve())),
        }

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """按 UTF-8 读取文本；超过 `max_bytes` 时抛 ValueError。"""
        return self.read_bytes(path, max_bytes=max_bytes).decode("utf-8")

    def read_bytes(self, path: str, *, max_bytes: int) -> bytes:
        """读取原始字节；先检查大小再读，超限抛 ValueError（不先物化整文件）。"""
        target = self._resolve(path)
        size = target.stat().st_size
        if size > max_bytes:
            raise ValueError(f"文件过大：{size} 字节（本次上限 {max_bytes} 字节）")
        return target.read_bytes()

    def list_dir(
        self, path: str, *, max_depth: int = 1, limit: int = 200
    ) -> list[tuple[str, str]]:
        """递归列出目录，返回 (kind, 相对路径)；kind 为 "d"/"f"。

        `max_depth` 限制递归层数，`limit` 限制返回条数；不跟随符号链接。
        """
        root = self._resolve(path)
        rows: list[tuple[str, str]] = []
        for current, dirs, files in os.walk(root, followlinks=False):
            depth = len(Path(current).relative_to(root).parts)
            if depth >= max_depth:
                dirs[:] = []
            for name in sorted(dirs):
                child = Path(current, name)
                rows.append(("d", self.relative_to_root(str(child))))
            for name in sorted(files):
                child = Path(current, name)
                rows.append(("f", self.relative_to_root(str(child))))
            if len(rows) >= limit:
                break
        return rows[:limit]

    def find_files(
        self,
        pattern: str,
        *,
        path: str | None = None,
        limit: int = 200,
    ) -> list[str]:
        """按 glob 样式匹配文件名或相对路径，返回排序后的相对路径列表。

        只返回普通文件、跳过符号链接，最多 `limit` 条。
        """
        root = self._resolve(path or ".")
        found: list[str] = []
        for target in root.rglob("*"):
            if not target.is_file() or target.is_symlink():
                continue
            rel = self.relative_to_root(str(target))
            if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(target.name, pattern):
                found.append(rel)
                if len(found) >= limit:
                    break
        found.sort()
        return found[:limit]

    def relative_to_root(self, path: str) -> str:
        """把绝对路径转成相对 root 的 posix 路径；越界抛 ValueError。"""
        target = Path(path).resolve()
        root = Path(self.root)
        try:
            return target.relative_to(root).as_posix()
        except ValueError as exc:
            raise ValueError(f"路径不在工作区内：{path}") from exc
