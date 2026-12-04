"""适配器的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

VerifyKind = Literal["tests", "syntax"]


@dataclass(frozen=True, slots=True)
class VerifyCommand:
    """一条宿主选定的验证命令。

    `manifest_derived=True` 表示命令文本来自工作区文件（Makefile/package.json/
    仓库内 wrapper）。自动 verify（不过审批）必须跳过这类命令。
    """

    command: str
    adapter: str
    kind: VerifyKind = "tests"
    manifest_derived: bool = False
    supports_selected: bool = False


class ProbeResult:
    """一次沙箱探测的结构化结果（只读、可缓存）。"""

    def __init__(self, lines: list[str] | tuple[str, ...]) -> None:
        """把探测输出整理为去重后的标记行集合。"""
        self.lines = frozenset(line.strip() for line in lines if line.strip())

    def has(self, marker: str) -> bool:
        """探测输出里是否有某个裸标记行（如 `HAS pytest`）。"""
        return marker in self.lines

    def file(self, name: str) -> bool:
        """工作区根下是否存在该文件（探测行的 `FILE <name>`）。"""
        return f"FILE {name}" in self.lines

    def binary(self, name: str) -> bool:
        """工具链是否可用（`BIN <name>`，含 `./mvnw` 这类仓库内 wrapper）。"""
        return f"BIN {name}" in self.lines

    def directory(self, name: str) -> bool:
        """工作区根下是否存在该目录（`DIR <name>`）。"""
        return f"DIR {name}" in self.lines
