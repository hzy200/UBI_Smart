"""适配器选择与命令缓存键。

`allow_manifest=False` 是自动 verify 的口径：只执行命令文本完全由宿主固定的
适配器；`npm test` / `make test` / 仓库内 wrapper 一律跳过。
"""

from __future__ import annotations

from ubismart.sandbox.wsl_exec import WslSandbox
from ubismart.tools.verify_adapters.adapters import (
    ADAPTERS,
    PYTHON_SYNTAX_COMMAND,
)
from ubismart.tools.verify_adapters.base import ProbeResult, VerifyCommand
from ubismart.tools.verify_adapters.probe import probe_workspace

SYNTAX_COMMAND = PYTHON_SYNTAX_COMMAND


def is_syntax_command(command: str) -> bool:
    """判断命令是否为 Python 语法兜底脚本（带 `__AGENT_SYNTAX__` 标记）。"""
    return "__AGENT_SYNTAX__" in str(command or "")


def select_command(
    probe: ProbeResult, *, allow_manifest: bool
) -> VerifyCommand | None:
    """纯函数：按优先级选择适配器；manifest 命令在自动 verify 下跳过。"""
    for adapter in ADAPTERS:
        command = adapter(probe)
        if command is None:
            continue
        if command.manifest_derived and not allow_manifest:
            continue
        return command
    return None


def _select(
    sandbox: WslSandbox, root: str, *, allow_manifest: bool
) -> VerifyCommand | None:
    """探测工作区后按优先级选命令（供缓存回调使用）。"""
    return select_command(
        probe_workspace(sandbox, root), allow_manifest=allow_manifest
    )


def detect_verify_command(
    sandbox: WslSandbox,
    root: str,
    *,
    override: str = "",
    allow_manifest: bool = True,
) -> VerifyCommand | None:
    """返回宿主选定的验证命令；没有可用命令返回 None。

    缓存与旧 `detect_test_command` 同口径：只缓存“探到了”且不是语法兜底的结果。
    """
    if override.strip():
        return VerifyCommand(
            command=override.strip(),
            adapter="custom",
            kind="syntax" if is_syntax_command(override) else "tests",
        )
    key = f"test_command:{root}:{int(allow_manifest)}"
    found = sandbox.cached_probe(
        key, lambda: _select(sandbox, root, allow_manifest=allow_manifest)
    )
    if found is None or found.kind == "syntax":
        # 不把“没探到/只探到语法兜底”记死：任务可能先建目录、后写测试。
        sandbox.forget_probe(key)
    return found
