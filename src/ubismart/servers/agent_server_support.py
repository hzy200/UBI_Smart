"""A3 Agent Server 的运行状态与 SSE 原语（P1.2）。

独立于 HTTP 路由，便于同进程回退与独立 Agent Server 复用同一套
RunState / SSE 语义，避免两套实现分叉。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from ubismart.events import ApprovalRequested, Event, SteeringApplied
from ubismart.runtime import AgentRuntime


class _ContextSecretStore:
    """运行期密钥只在 A3 内存；A2 每次请求短期注入。"""

    def __init__(self, keys: dict[str, str] | None = None) -> None:
        """复制一份密钥表，避免调用方后续修改原字典影响运行中的 runtime。"""
        self._keys = dict(keys or {})

    def get(self, name: str) -> str:
        """读取密钥；不存在返回空串（调用方据此判定“未配置”）。"""
        return self._keys.get(str(name), "")

    def set(self, name: str, value: str) -> None:
        """写入/覆盖一个密钥（仅本进程内存）。"""
        self._keys[str(name)] = str(value)

    def delete(self, name: str) -> None:
        """删除密钥；不存在时静默返回。"""
        self._keys.pop(str(name), None)

    def has(self, name: str) -> bool:
        """判断密钥是否存在且非空。"""
        return bool(self.get(name))


@dataclass
class RunState:
    """单个 `(tenant, thread)` 的运行时状态与事件缓冲。

    `events` 按 `seq` 升序保存用于重放；`seq` 在跨进程传输另有起点时会抬升。
    `suspended` 表示以审批/暂停收尾（不发 RunFinished）；`subscribers` 是
    在线的 SSE 订阅队列，`task` 持有消费 runtime 事件的强引用。
    """

    key: tuple[str, str]
    thread_id: str
    runtime: AgentRuntime
    events: deque[tuple[int, Event]] = field(default_factory=deque)
    chars: int = 0
    seq: int = 0
    done: bool = False
    suspended: bool = False
    updated: float = field(default_factory=time.monotonic)
    task: Any = None
    subscribers: list[asyncio.Queue] = field(default_factory=list)


def _sse(event: Event) -> str:
    """把领域事件编码为单条 SSE 帧（无 id，用于不支持重放的场景）。"""
    return f"data: {event.model_dump_json()}\n\n"


def _sse_with_id(event: Event, seq: int) -> str:
    """把领域事件编码为带 `id: seq` 的 SSE 帧，供 `Last-Event-ID` 续传。"""
    return f"id: {seq}\ndata: {event.model_dump_json()}\n\n"


def _is_suspended(event: Event) -> bool:
    """该事件是否代表“挂起收尾”：审批请求或 steering 暂停。

    挂起时 runtime 会被保留（不能按普通结束清理），以便后续 resume。
    """
    return isinstance(event, ApprovalRequested) or (
        isinstance(event, SteeringApplied) and event.action == "pause"
    )


def _terminal_payload(payload: str) -> bool:
    """判断已序列化的事件载荷是否终止一次 SSE 订阅。

    与 `_is_suspended` 同源：`approval_requested`、`run_finished/run_failed`
    与 `steering_applied(pause)` 之后不再推送。解析失败按非终止处理。
    """
    try:
        data = json.loads(payload)
    except ValueError:
        return False
    kind = data.get("type")
    if kind in {"run_finished", "run_failed", "approval_requested"}:
        return True
    return kind == "steering_applied" and data.get("action") == "pause"


def _safe_tenant(value: str) -> str:
    """把租户名归一为可用作目录/键的安全片段；空值回退 `local`。"""
    text = re.sub(r"[^A-Za-z0-9_.-]", "", str(value or ""))[:64]
    return text or "local"
