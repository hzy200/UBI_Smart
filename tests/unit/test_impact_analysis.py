"""改动文件 → 相关测试文件的影响分析。

验证 related_test_paths 如何按文件名把源码映射到对应测试（tests/test_x.py
与 x_test.py 两种命名），改动测试文件时直接纳入，无可命中时返回空以便回退全量。
"""

from __future__ import annotations

from ubismart.sandbox.wsl_exec import ExecResult
from ubismart.tools.testrun import related_test_paths

ROOT = "/ws"


class _FakeSandbox:
    """假沙箱：run 时把预置的测试文件列表按行输出。"""

    def __init__(self, files: list[str]) -> None:
        """保存预置测试文件列表。"""
        self.files = files

    def run(
        self, command: str, *, cwd: str | None = None, timeout: int | None = None
    ) -> ExecResult:
        """把文件列表按行拼成命令输出。"""
        return ExecResult(
            command=command,
            exit_code=0,
            stdout="\n".join(self.files),
            stderr="",
            duration_ms=0,
        )


def test_maps_source_files_to_matching_tests() -> None:
    """src/calc.py → tests/test_calc.py、pkg/foo.py → pkg/foo_test.py，结果排序。"""
    sandbox = _FakeSandbox(
        [
            "tests/test_calc.py",
            "tests/test_other.py",
            "pkg/foo_test.py",
        ]
    )

    assert related_test_paths(
        sandbox, ROOT, ["src/calc.py", "pkg/foo.py"]  # type: ignore[arg-type]
    ) == ["pkg/foo_test.py", "tests/test_calc.py"]


def test_changed_test_file_is_included_directly() -> None:
    """改动的本身就是测试文件时直接纳入，不走映射。"""
    sandbox = _FakeSandbox(["tests/test_calc.py"])

    assert related_test_paths(
        sandbox, ROOT, ["tests/test_calc.py"]  # type: ignore[arg-type]
    ) == ["tests/test_calc.py"]


def test_no_match_returns_empty_for_full_verification_fallback() -> None:
    """没有命中的测试时返回空，交由调用方回退到全量验证。"""
    sandbox = _FakeSandbox(["tests/test_calc.py"])

    assert related_test_paths(
        sandbox, ROOT, ["src/unknown.py"]  # type: ignore[arg-type]
    ) == []
