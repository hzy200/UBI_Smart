"""补实现阶段的写闸门：只允许改源码/配置文件。

`ensure_write` 补一步实现时会把 `require_code_write` 置真；本模块负责判定
哪些写入会被拒绝。它是**质量护栏**而不是安全边界：按扩展名分类天然是
启发式的（无扩展名脚本、Notebook、文档里的可执行示例都在判定之外），
不要把这里当成防止任意写入的机制。
"""

from __future__ import annotations

import os
from typing import Any

from ubismart.tools.files import (
    EDIT_MANY_TOOL_NAME,
    EDIT_TOOL_NAME,
    WRITE_TOOL_NAME,
)

# `code_dirty` 只认这些扩展名。报告/文档/日志（.md/.txt/.rst/.log/图片）
# 不算源码改动，否则“写一份审计报告”会绕过实现护栏。
CODE_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".kts",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".cxx",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".scala",
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".lua",
        ".sql",
        ".vue",
        ".svelte",
        ".html",
        ".css",
        ".scss",
        ".less",
        ".dart",
        ".ex",
        ".exs",
        ".erl",
        ".hrl",
        ".fs",
        ".fsx",
        ".clj",
        ".cljs",
        ".groovy",
        ".pl",
        ".pm",
        ".r",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
    }
)

CODE_WRITE_GATE_TOOLS = frozenset(
    {WRITE_TOOL_NAME, EDIT_TOOL_NAME, EDIT_MANY_TOOL_NAME}
)
CODE_WRITE_GATE_MESSAGE = (
    "错误：当前处于补实现阶段，只允许修改源码/配置文件。"
    "报告、文档、日志等非代码文件会被拒绝；"
    "请用 file_write / file_edit 修改实际代码，不要用报告代替实现。"
)


def is_code_path(path: str) -> bool:
    """按扩展名判断是否为源码/配置文件（大小写不敏感）。

    这是启发式：无扩展名脚本、Notebook 等不在判定内，不能当作安全边界。
    """
    return os.path.splitext(str(path).lower())[1] in CODE_SUFFIXES


def write_paths(name: str, args: dict[str, Any]) -> list[str]:
    """提取一次文件写入/编辑会触及的路径；`edit_many` 支持批量 edits。

    参数项可能是 dict 或对象，两种形态都兼容；没有路径时返回空列表。
    """
    if name == EDIT_MANY_TOOL_NAME:
        edits = args.get("edits") or []
        paths: list[str] = []
        for item in edits:
            if hasattr(item, "get"):
                path = item.get("path")
            else:
                path = getattr(item, "path", "")
            if path:
                paths.append(str(path))
        return paths
    path = args.get("path")
    return [str(path)] if path else []


def blocks_non_code_write(name: str, args: dict[str, Any]) -> bool:
    """补实现阶段只允许代码/配置文件；报告/文档写入直接拒绝。"""
    if name not in CODE_WRITE_GATE_TOOLS:
        return False
    paths = write_paths(name, args)
    return bool(paths) and not any(is_code_path(path) for path in paths)
