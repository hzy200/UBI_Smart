"""执行请求/响应与后端协议（A4 契约）。

定义 A3→A4 的唯一数据形状：`ExecutionRequest` 描述一次带幂等键的执行，
`ExecutionResult` 是对应回执；`ExecutionBackend` 是 sandbox/host 两种后端
共同实现的运行协议。本模块只做数据与协议声明，不含任何执行逻辑，也不做
审批或命令分级。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from ubismart.workspace.model import WorkspaceKind

ExecutionTarget = Literal["auto", "host", "sandbox"]

# 允许的 target 取值集合；`auto` 由 ExecutionService 按 workspace_kind 解析。
EXECUTION_TARGETS: frozenset[str] = frozenset({"auto", "host", "sandbox"})


def normalize_execution_target(value: str | None) -> ExecutionTarget:
    """未知/空 target 按 `auto` 处理；路由层再做 kind 冲突检查。"""
    text = str(value or "").strip().lower()
    return text if text in EXECUTION_TARGETS else "auto"  # type: ignore[return-value]


class ExecutionError(RuntimeError):
    """执行契约的调用方错误（参数非法、后端未配置等）。"""


class ExecutionConflict(ExecutionError):
    """同一个 op_id 被用于不同的请求。

    这是幂等键的冲突语义：op_id 一旦落盘就代表唯一一次执行意图，
    payload 不同说明调用方复用了键，必须拒绝而不是悄悄覆盖。
    """


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    """一次执行请求；`op_id` 是幂等键，同一 run 内 `seq` 单调递增。

    字段语义：
    - `op_id`：幂等键，同一 op_id + 相同 payload 重放会命中回执；
    - `kind`：执行类型（run/read_file/write_file/git/snapshot/restore…）；
    - `workspace_kind` 与 `target`：路由字段，冲突时拒绝而不静默改道；
    - `grant_id`：host 后端使用的 A2L 本地授权引用（服务端不持有 scope）；
    - `timeout_s` / `capture_limit`：传给后端的执行时限与输出上限。
    """

    op_id: str
    kind: str
    workspace_id: str = ""
    workspace_kind: WorkspaceKind = "sandbox"
    target: ExecutionTarget = "auto"
    grant_id: str = ""
    run_id: str = ""
    tool_call_id: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    timeout_s: float = 60.0
    capture_limit: int = 0


@dataclass(slots=True)
class ExecutionResult:
    """一次执行的回执；由 ExecutionJournal 持久化并在重放时回填。

    `status` 是字符串而非布尔，用来保留"结果未知/取消"这类三态语义：
    `ok`/`failed`/`timeout`/`error`/`unsupported`/`unknown`/`cancelled`。
    `replayed=True` 表示本次是命中已有回执，而非真正执行。
    """

    op_id: str
    seq: int
    kind: str
    status: str
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    data: dict[str, Any] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    snapshot_ids: list[str] = field(default_factory=list)
    receipt_id: str = ""
    replayed: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        """序列化为可写入 JSONL 回执的纯数据字典。"""
        return {
            "op_id": self.op_id,
            "seq": self.seq,
            "kind": self.kind,
            "status": self.status,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
            "data": self.data,
            "artifacts": list(self.artifacts),
            "snapshot_ids": list(self.snapshot_ids),
            "receipt_id": self.receipt_id,
            "replayed": self.replayed,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ExecutionResult:
        """从回执 JSON 还原结果；缺失字段用安全的默认值兜底。

        旧版本回执可能缺少新增字段，这里刻意宽松解析，避免升级后历史
        op_id 无法重放。
        """
        return cls(
            op_id=str(payload.get("op_id") or ""),
            seq=int(payload.get("seq") or 0),
            kind=str(payload.get("kind") or ""),
            status=str(payload.get("status") or "error"),
            exit_code=payload.get("exit_code"),
            stdout=str(payload.get("stdout") or ""),
            stderr=str(payload.get("stderr") or ""),
            duration_ms=int(payload.get("duration_ms") or 0),
            data=dict(payload.get("data") or {}),
            artifacts=list(payload.get("artifacts") or []),
            snapshot_ids=list(payload.get("snapshot_ids") or []),
            receipt_id=str(payload.get("receipt_id") or ""),
            replayed=bool(payload.get("replayed", False)),
            error=str(payload.get("error") or ""),
        )


class ExecutionBackend(Protocol):
    """A4 适配器；只负责执行，不做审批/命令分级。

    sandbox 与 host 后端都实现该协议；调用方不感知底层是 WSL 还是 A2L。
    `run` 的返回形状由后端决定（通常是 `ExecResult`），上层按属性访问。
    """

    def capabilities(self) -> dict[str, Any]:
        """返回后端能力摘要（shell/git/快照等），供 A3 选择可行操作。"""
        ...

    def run(
        self,
        command: str,
        *,
        cwd: str,
        timeout: float,
        capture_limit: int,
    ) -> Any:
        """在工作区内执行命令；host 后端对任意 shell 直接拒绝。"""
        ...

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """读取文本文件；调用方负责传入读取上限。"""
        ...

    def write_bytes(self, path: str, data: bytes) -> int:
        """写入字节并返回写入长度；具体快照/原子性由后端保证。"""
        ...

    def list_dir(
        self, path: str, *, max_depth: int = 1, limit: int = 200
    ) -> list[tuple[str, str]]:
        """列出目录，返回 `(kind, path)` 元组列表（kind 多为 d/f）。"""
        ...

    def stat(self, path: str) -> Any:
        """返回路径状态（存在性/类型/大小等），形状由后端决定。"""
        ...
