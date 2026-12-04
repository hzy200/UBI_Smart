"""包管理器可用性探测：pip 缺失时回退 python3 -m pip。"""

from __future__ import annotations

from ubismart.sandbox.wsl_exec import ExecResult
from ubismart.tools.deps import resolve_manager


class _FakeSandbox:
    """按可用标记返回成败的沙箱桩。"""
    def __init__(self, available: set[str]) -> None:
        """保存可用命令标记集合。"""
        self.available = available

    def run(self, command: str, **_kwargs) -> ExecResult:
        """命令含可用标记则成功，否则失败。"""
        ok = any(marker in command for marker in self.available)
        return ExecResult(
            command=command,
            exit_code=0 if ok else 1,
            stdout="",
            stderr="",
            duration_ms=1,
        )


def test_resolve_manager_prefers_pip_when_available() -> None:
    """pip 可直接调用时原样返回命令行，不做多余改写。"""
    sandbox = _FakeSandbox({"command -v pip"})
    assert resolve_manager(sandbox, ["pip", "list"]) == ["pip", "list"]


def test_resolve_manager_falls_back_to_python_module_pip() -> None:
    """pip 不在 PATH 但 `python3 -m pip` 可用时，改写成模块调用形式。"""
    sandbox = _FakeSandbox({"python3 -m pip --version"})
    assert resolve_manager(sandbox, ["pip", "install"]) == [
        "python3",
        "-m",
        "pip",
        "install",
    ]


def test_resolve_manager_returns_none_when_nothing_is_available() -> None:
    """任何包管理器都不可用时返回 None，而不是猜一个命令去执行。"""
    sandbox = _FakeSandbox(set())
    assert resolve_manager(sandbox, ["pip", "list"]) is None
    assert resolve_manager(sandbox, ["uv", "add"]) is None


def test_resolve_manager_checks_other_managers() -> None:
    """探测不只针对 pip：uv 等其它管理器可用时同样原样放行。"""
    sandbox = _FakeSandbox({"command -v uv"})
    assert resolve_manager(sandbox, ["uv", "add"]) == ["uv", "add"]
