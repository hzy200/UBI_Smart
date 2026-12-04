"""兼容层：A2↔A3 协议对象已下沉到 `ubismart.agent_protocol`。

这里只做原样 re-export，不定义任何协议逻辑：

- `AGENT_API_VERSION` / `AGENT_CAPABILITIES`：A2 与 A3 启动时握手用的
  版本号与能力集合；
- `AgentMeta` / `Compatibility`：握手结果的载体；
- `check_compatibility`：判定双方版本/能力是否兼容。

保留此模块是为了不打断既有导入；新代码请直接使用 `agent_protocol`。
"""

from __future__ import annotations

from ubismart.agent_protocol import (
    AGENT_API_VERSION,
    AGENT_CAPABILITIES,
    AgentMeta,
    Compatibility,
    check_compatibility,
)

__all__ = [
    "AGENT_API_VERSION",
    "AGENT_CAPABILITIES",
    "AgentMeta",
    "Compatibility",
    "check_compatibility",
]
