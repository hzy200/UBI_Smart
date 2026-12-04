"""多语言抽样与轻量符号提取。"""

from __future__ import annotations

from typing import Any

from ubismart.config import Settings
from ubismart.knowledge import polyglot
from ubismart.knowledge.architecture import build_arch_index
from ubismart.knowledge.polyglot import extract_symbols


class _FakeFs:
    """模拟 SandboxFs 的计数与源码收集并记录调用。"""
    def __init__(self, sandbox: Any, root: str) -> None:
        """初始化调用记录与各语言文件计数。"""
        self.calls: list[dict[str, Any]] = []
        self.counts = {"python": 8, "web": 4, "go": 2}

    def count_files(self, groups, *, exclude_dirs=()):  # noqa: ANN001
        """返回预设的语言文件计数。"""
        return dict(self.counts)

    def collect_sources(
        self,
        suffixes,
        *,
        exclude_dirs=(),
        max_files=2000,
        max_file_bytes=1_000_000,
        max_total_bytes=32_000_000,
    ):  # noqa: ANN001
        """记录后缀与上限，并返回一份伪源码。"""
        self.calls.append(
            {"suffixes": tuple(suffixes), "max_files": max_files}
        )
        suffix = tuple(suffixes)[0]
        return {f"file{len(self.calls)}{suffix}": "content"}


def test_collect_arch_sources_allocates_per_language(monkeypatch) -> None:
    """按语言分配采样预算且不超过总上限，并统计语言计数。"""
    fake = _FakeFs(object(), "/ws")
    monkeypatch.setattr(polyglot, "SandboxFs", lambda s, r: fake)
    settings = Settings(
        _env_file=None,
        arch_max_files=14,
        arch_max_file_bytes=1000,
        arch_max_total_bytes=1_000_000,
    )

    sources, stats = polyglot.collect_arch_sources(
        object(), "/ws", settings  # type: ignore[arg-type]
    )

    assert len(fake.calls) == 3
    assert sum(call["max_files"] for call in fake.calls) <= 14
    assert stats["languages"] == {"python": 8, "web": 4, "go": 2}
    assert stats["sampled"] == len(sources)


def test_extract_symbols_per_language() -> None:
    """TS、Go、Rust、Java 的轻量符号提取结果正确。"""
    assert "def hello" in extract_symbols(
        "a.ts", "export async function hello() {}"
    )
    assert "class Widget" in extract_symbols(
        "a.ts", "export class Widget {}"
    )
    assert "def Run" in extract_symbols("a.go", "func (s *S) Run() {}")
    assert "class Shape" in extract_symbols(
        "a.rs", "pub struct Shape { x: i32 }"
    )
    assert "class App" in extract_symbols(
        "Main.java", "public class App {}"
    )


def test_build_arch_index_includes_non_python_symbols_and_languages() -> None:
    """架构索引包含非 Python 符号与语言统计。"""
    arch = build_arch_index(
        {
            "pkg/core.py": "def run():\n    return 1\n",
            "web/app.ts": "export class View {}",
            "cmd/main.go": "func main() {}",
        },
        sample={"languages": {"python": 1, "web": 1, "go": 1}},
    )

    assert arch.symbols["web/app.ts"] == ["class View"]
    assert arch.symbols["cmd/main.go"] == ["def main"]
    assert arch.languages == {"python": 1, "web": 1, "go": 1}
    assert arch.sample["languages"]["web"] == 1
    assert "pkg.core" in arch.module_files
