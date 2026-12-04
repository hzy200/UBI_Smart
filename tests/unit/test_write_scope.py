"""写 worker 的 write_scope 必须在 I/O 之前生效。"""

from __future__ import annotations

from typing import Any

import pytest

from ubismart.config import Settings
from ubismart.sandbox.fs import FileStat
from ubismart.sandbox.pathguard import ensure_inside
from ubismart.tools import files as files_module
from ubismart.tools.files import _changed_since_read


class _FakeFs:
    """内存版假文件系统，记录写入内容。"""
    instances: list[_FakeFs] = []

    def __init__(self, sandbox: Any, root: str, *, cache: Any = None) -> None:
        """保存根路径与写入表并登记实例。"""
        self.root = root
        self.writes: dict[str, str] = {}
        type(self).instances.append(self)

    def lexical(self, path: str) -> str:
        """按工作区根做词法规范化。"""
        return ensure_inside(path, self.root, cwd=self.root)

    def probe(self, path: str) -> tuple[str, FileStat]:
        """返回规范化路径与「不存在」的文件状态。"""
        target = self.lexical(path)
        return target, FileStat(
            exists=False, is_file=False, size=0, real_path=target
        )

    def read_text(
        self, path: str, *, max_bytes: int, use_cache: bool = True
    ) -> str:
        """返回空文本（只读桩）。"""
        return ""

    def read_for_update(self, path: str, *, max_bytes: int):
        """返回路径、状态与空的读取记录。"""
        target = self.lexical(path)
        return target, FileStat(
            exists=False, is_file=False, size=0, real_path=target
        ), None

    def cached_bytes(self, path: str) -> bytes | None:
        """固定返回无缓存。"""
        return None

    def invalidate(self, path: str) -> None:
        """空实现：无需失效缓存。"""
        return None

    def write_text(self, path: str, content: str) -> int:
        """记录写入内容并返回字节数。"""
        self.writes[path] = content
        return len(content.encode("utf-8"))

    def write_many(self, files: dict[str, str]) -> int:
        """批量记录写入并返回总字节数。"""
        self.writes.update(files)
        return sum(len(content.encode("utf-8")) for content in files.values())

    def mkdir(self, path: str) -> str:
        """返回规范化后的目录路径。"""
        return self.lexical(path)

    def list_dir(self, path: str, *, max_depth: int = 1, limit: int = 200):
        """固定返回空目录列表。"""
        return []


@pytest.fixture
def file_tools(monkeypatch: pytest.MonkeyPatch):
    """以假文件系统构建允许写、限定 write_scope 的文件工具集。"""
    monkeypatch.setattr(files_module, "SandboxFs", _FakeFs)
    settings = Settings(_env_file=None, wsl_workspace="/ws")
    tools = files_module.build_file_tools(
        settings,
        object(),  # type: ignore[arg-type]
        allow_write=True,
        write_scope=["app/allowed"],
    )
    return {tool.name: tool for tool in tools}, settings


def test_changed_since_read_detects_external_modification() -> None:
    """读后原内容变化说明被外部改动；缺任一侧记录时不妄判。"""
    assert _changed_since_read(b"old\n", "new\n") is True
    assert _changed_since_read(b"same\n", "same\n") is False
    # 没有读取记录（或文件已不存在）时不猜。
    assert _changed_since_read(None, "new\n") is False
    assert _changed_since_read(b"old\n", None) is False


def test_write_outside_scope_is_rejected_before_io(file_tools) -> None:
    """写入超出 write_scope 时在落盘前拒绝，错误信息带路径。"""
    tools, _settings = file_tools
    output = tools["file_write"].invoke(
        {
            "path": "app/other.py",
            "content": "x = 1\n",
            "reason": "越界测试",
        }
    )
    assert "write_scope" in output
    assert "app/other.py" in output


def test_edit_outside_scope_is_rejected_before_read(file_tools) -> None:
    """编辑越界在读取前就被拒绝，不产生任何 I/O。"""
    tools, _settings = file_tools
    output = tools["file_edit"].invoke(
        {
            "path": "app/other.py",
            "old_string": "a",
            "new_string": "b",
            "reason": "越界测试",
        }
    )
    assert "write_scope" in output


def test_sensitive_file_is_rejected_even_inside_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即便在 write_scope 内，敏感文件仍被写保护拦截且不落盘。"""
    monkeypatch.setattr(files_module, "SandboxFs", _FakeFs)
    settings = Settings(_env_file=None, wsl_workspace="/ws")
    tools = files_module.build_file_tools(
        settings,
        object(),  # type: ignore[arg-type]
        allow_write=True,
        write_scope=[".env", "app"],
    )
    write = {tool.name: tool for tool in tools}["file_write"]

    output = write.invoke(
        {"path": ".env", "content": "SECRET=1\n", "reason": "测试"}
    )

    assert "敏感写保护" in output
    assert not _FakeFs.instances[-1].writes


def test_write_inside_scope_reaches_the_filesystem(file_tools) -> None:
    """范围内写入正常落盘，路径按工作区根拼接。"""
    tools, _settings = file_tools
    fs = _FakeFs.instances[-1]
    output = tools["file_write"].invoke(
        {
            "path": "app/allowed/new.py",
            "content": "x = 1\n",
            "reason": "合法写入",
        }
    )
    assert "write_scope" not in output
    assert "已创建" in output
    assert "/ws/app/allowed/new.py" in fs.writes
