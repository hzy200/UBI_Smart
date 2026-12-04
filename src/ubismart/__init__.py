"""基于 LangGraph 的终端原生编程智能体。

包根只放版本号与跨层共享的协议版本常量，避免导入期拉起任何子模块。
模块职责与分层见 `docs/ARCHITECTURE.md`。
"""

# 发布包版本（PyPI/自述用）；与内部协议版本 `AGENT_API_VERSION` 相互独立。
__version__ = "0.1.0"

# A2 ↔ A3 内部协议版本。只在破坏性变更时递增；A2 拒绝不同的主版本。
AGENT_API_VERSION = 1
