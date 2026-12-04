"""终端 TUI 前端包（架构中的 A1 前端）。

TUI 只消费 `AgentRuntime` 产出的领域事件，不导入 `tools/` 或 `sandbox/`，
因此无法绕过命令审批（见 `tests/unit/test_architecture.py`）。
"""

from ubismart.tui.app import AgentTuiApp

__all__ = ["AgentTuiApp"]
