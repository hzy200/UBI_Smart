"""A3→A4 执行契约（Phase C）。

`ExecutionService` 是编排面（A3）调用执行面（A4）的唯一入口：它负责请求/
回执映射、按 `op_id` 幂等去重与按 run 分配执行序号，但**不做审批、不做
命令分级**——那些属于 A3 的职责，A4 只做路径/能力二次强制。

执行后端按 `target` 分成两支，二者共享同一套 `ExecutionRequest` 契约：

- **sandbox 后端**：现有 WSL/Linux 沙箱（`SandboxExecutionBackend`），可跑
  shell、git、快照与 worktree；
- **host 后端**：Windows/Linux 客户端 NTFS 工作区（`HostExecutionBackend`），
  通过 A2L typed op 执行，当前只开放只读/受控写，绝不接收任意 shell。

本模块只重导出对外契约；具体实现在同目录其余模块里。
"""

from ubismart.execution.contracts import (
    ExecutionBackend,
    ExecutionConflict,
    ExecutionRequest,
    ExecutionResult,
    ExecutionTarget,
    normalize_execution_target,
)
from ubismart.execution.file_access import FileAccess, SandboxFileAccess
from ubismart.execution.host_backend import (
    HostCaller,
    HostCallError,
    HostExecutionBackend,
)
from ubismart.execution.host_file_access import HostFileAccess
from ubismart.execution.sandbox_backend import SandboxExecutionBackend
from ubismart.execution.sandbox_proxy import ExecutionSandbox
from ubismart.execution.service import ExecutionService

__all__ = [
    "ExecutionBackend",
    "ExecutionConflict",
    "ExecutionRequest",
    "ExecutionResult",
    "ExecutionService",
    "ExecutionSandbox",
    "ExecutionTarget",
    "FileAccess",
    "HostCallError",
    "HostCaller",
    "HostExecutionBackend",
    "HostFileAccess",
    "SandboxExecutionBackend",
    "SandboxFileAccess",
    "normalize_execution_target",
]
