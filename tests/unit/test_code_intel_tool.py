"""code_intel 工具的分支：未配置/只读/文件错误/LSP 成功与失败。"""

from __future__ import annotations

from types import SimpleNamespace

from ubismart.config import Settings
from ubismart.sandbox.pathguard import SandboxPathError
from ubismart.tools.artifacts import unpack
from ubismart.tools.code_intel import (
    _render_diagnostics,
    _render_locations,
    build_code_intel_tool,
)


class _FS:
    """最小文件系统桩：可切换「不是普通文件」与读取失败两种分支。"""

    is_file = True
    content = "def f():\n    pass\n"

    def probe(self, path: str):
        """回显拼接后的路径与存在/是否文件元数据。"""
        return f"/tmp/ws/{path}", SimpleNamespace(
            exists=True, is_file=self.is_file
        )

    def read_text(self, _path: str, max_bytes: int = 0) -> str:
        """非文件时抛越权错误，否则返回预置内容。"""
        if not self.is_file:
            raise SandboxPathError("not a file")
        return self.content


class _Lsp:
    """假 LSP 客户端：`fail=True` 时查询抛错，用于验证降级与去重启动。"""

    def __init__(self, **_kwargs) -> None:
        """初始化关闭/失败标志与诊断行。"""
        self.closed = False
        self.fail = False
        self.diagnostics_rows: list[dict] = []

    def initialize(self) -> None:
        """初始化桩：无需真实握手。"""
        pass

    def alive(self) -> bool:
        """未关闭即视为存活。"""
        return not self.closed

    def did_open(self, path: str, text: str) -> None:
        """打开文档桩：本测试不依赖真实打开。"""
        pass

    def definition(self, path: str, line: int, column: int):
        """失败标志置位时抛错，否则返回当前光标位置。"""
        if self.fail:
            raise RuntimeError("lsp crashed")
        return [(path, line, column)]

    def references(self, path: str, line: int, column: int):
        """返回下一行的引用位置。"""
        return [(path, line + 1, column)]

    def diagnostics(self, path: str, *, wait: float):
        """失败标志置位时抛错，否则返回预置诊断行。"""
        if self.fail:
            raise RuntimeError("lsp crashed")
        return self.diagnostics_rows

    def close(self) -> None:
        """标记客户端已关闭。"""
        self.closed = True


def _tool(monkeypatch, *, allow_lsp: bool = True, lsp_command: str = "lsp"):
    """构造 code_intel 工具，并把 FS/LSP 替换成假实现，返回工具与假 LSP。"""
    import ubismart.tools.code_intel as module

    fake = _Lsp()
    monkeypatch.setattr(module, "SandboxFs", lambda _sandbox, _root: _FS())
    monkeypatch.setattr(module, "LspClient", lambda *a, **k: fake)
    module_fake = fake

    settings = Settings(
        _env_file=None,
        wsl_workspace="/tmp/ws",
        lsp_command=lsp_command,
        max_output_chars=2000,
    )
    tool = build_code_intel_tool(settings, object(), allow_lsp=allow_lsp)
    return tool, module_fake


def _invoke(tool, **args):
    """调用工具并解包成 (正文, artifact) 便于断言。"""
    text, artifact = unpack(tool.invoke(args))
    return text, artifact


def test_disabled_and_unconfigured_are_skipped(monkeypatch) -> None:
    """只读会话或未配置 LSP 时标记 skipped，正文说明原因而非报错。"""
    tool, _ = _tool(monkeypatch, allow_lsp=False)
    text, artifact = _invoke(
        tool, action="definition", path="a.py", reason="x"
    )
    assert artifact["skipped"] and "只读会话" in text

    tool, _ = _tool(monkeypatch, lsp_command="")
    text, artifact = _invoke(
        tool, action="definition", path="a.py", reason="x"
    )
    assert artifact["skipped"] and "未配置" in text


def test_file_errors_are_reported(monkeypatch) -> None:
    """目标不是普通文件、或读取越权时，返回 ok=False 并给出可读原因。"""
    tool, _ = _tool(monkeypatch)
    original = _FS.is_file
    try:
        _FS.is_file = False
        text, artifact = _invoke(
            tool, action="definition", path="a.py", reason="x"
        )
        assert artifact["ok"] is False and "不是普通文件" in text
    finally:
        _FS.is_file = original

    tool, _ = _tool(monkeypatch)
    import ubismart.tools.code_intel as module

    class _Broken(_FS):
        """读取必失败的 FS 桩，用于验证越权/读取错误分支。"""
        def read_text(self, *_args, **_kwargs):
            """无条件抛 SandboxPathError，模拟读取被拒。"""
            raise SandboxPathError("denied")

    module.SandboxFs = lambda _sandbox, _root: _Broken()
    text, artifact = _invoke(
        tool, action="definition", path="a.py", reason="x"
    )
    assert artifact["ok"] is False and "无法读取" in text


def test_definition_references_and_diagnostics(monkeypatch) -> None:
    """定义/引用/诊断三种查询渲染成 path:line:col 与分级诊断文本。"""
    tool, fake = _tool(monkeypatch)
    text, artifact = _invoke(
        tool, action="definition", path="a.py", line=2, column=3, reason="定位"
    )
    assert artifact["ok"] and "/tmp/ws/a.py:2:3" in text

    text, _ = _invoke(
        tool, action="references", path="a.py", line=2, column=3, reason="引用"
    )
    assert "/tmp/ws/a.py:3:3" in text

    fake.diagnostics_rows = [
        {
            "severity": 2,
            "range": {"start": {"line": 4}},
            "source": "pyright",
            "code": "reportX",
            "message": "未使用变量",
        }
    ]
    text, artifact = _invoke(
        tool, action="diagnostics", path="a.py", reason="诊断"
    )
    assert artifact["ok"] and "5: [warning] [pyright/reportX]" in text


def test_lsp_failure_disables_client_and_truncates(monkeypatch) -> None:
    """LSP 崩溃后禁用客户端、后续调用直接跳过，避免反复重启拖慢流程。"""
    tool, fake = _tool(monkeypatch)
    fake.fail = True
    text, artifact = _invoke(
        tool, action="definition", path="a.py", reason="失败"
    )
    assert artifact["ok"] is False and artifact["skipped"]
    assert "LSP 查询失败" in text
    assert fake.closed is True

    # 后续调用不再重复启动 LSP。
    text, artifact = _invoke(
        tool, action="definition", path="a.py", reason="再次"
    )
    assert artifact["skipped"]

    tool, fake = _tool(monkeypatch)
    fake.diagnostics_rows = []
    text, _ = _invoke(
        tool, action="diagnostics", path="a.py", reason="空诊断"
    )
    assert "没有诊断" in text


def test_render_helpers() -> None:
    """渲染函数：空结果给出占位文案，行号从 0 基偏移转换为 1 基展示。"""
    assert _render_locations([]) == "未找到位置。"
    assert _render_locations([("a.py", 1, 2)]) == "a.py:1:2"
    assert _render_diagnostics([]) == "没有诊断。"
    rendered = _render_diagnostics(
        [
            {"severity": 1, "message": "错误"},
            {
                "severity": 99,
                "range": {"start": {"line": 0}},
                "source": "srv",
                "message": "未知级别",
            },
        ]
    )
    assert "1: [error] 错误" in rendered
    assert "1: [info] [srv] 未知级别" in rendered
