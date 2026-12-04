"""验证适配器（RFC-0013 P2）。

把“项目用什么命令验证”从单一探测函数拆成按生态注册的适配器。安全边界不变：
自动 verify 只执行**命令文本由宿主固定**的适配器；`manifest_derived=True` 的
命令（`npm test` / `make test` / 仓库内 wrapper）只在 `allow_manifest=True`
（即走审批的 `run_tests`）时使用。
"""

from ubismart.tools.verify_adapters.base import ProbeResult, VerifyCommand
from ubismart.tools.verify_adapters.probe import probe_script, probe_workspace
from ubismart.tools.verify_adapters.registry import (
    SYNTAX_COMMAND,
    detect_verify_command,
    is_syntax_command,
    select_command,
)

__all__ = [
    "ProbeResult",
    "SYNTAX_COMMAND",
    "VerifyCommand",
    "detect_verify_command",
    "is_syntax_command",
    "probe_script",
    "probe_workspace",
    "select_command",
]
