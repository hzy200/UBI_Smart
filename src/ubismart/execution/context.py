"""工具调用级的执行上下文（Phase C2）。

工具本身没有 `op_id`，但图节点知道 `run_id + tool_call_id`。这里用
ContextVar 把二者传进同步工具，`ExecutionSandbox` 据此生成稳定的 op_id：
同一个工具调用重试/恢复时序号从 1 重新开始，命中执行回执，避免重复副作用。
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class ToolExecution:
    """一次工具调用在同步栈上的执行身份。

    由 `tool_execution_context` 注入，生命周期与一次工具调用一致。计数器
    从 1 起算，保证同一 `run_id + call_id` 在重试/恢复时生成相同的 op_id
    序列，从而命中执行回执、避免重复副作用。
    """

    run_id: str
    call_id: str
    _counter: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def next_op_id(self) -> str:
        """返回本次调用的下一个稳定 op_id，并推进内部计数。

        加锁是因为工具可能在线程池里并发执行；空 `run_id`/`call_id` 用占位
        词兜底，避免生成以冒号开头的畸形键。
        """
        with self._lock:
            self._counter += 1
            return f"{self.run_id or 'run'}:{self.call_id or 'call'}:{self._counter}"


# 单例 ContextVar：绑定到当前 asyncio 任务/线程上下文，天然隔离不同工具调用。
_CURRENT: ContextVar[ToolExecution | None] = ContextVar(
    "ubismart_tool_execution", default=None
)


@contextmanager
def tool_execution_context(
    run_id: str, call_id: str
) -> Iterator[ToolExecution]:
    """在 `with` 块内绑定当前工具调用的执行身份。

    始终在 `finally` 中复位 ContextVar，即使工具抛异常也不会把身份泄漏到
    同一线程处理的下一次调用。
    """
    ctx = ToolExecution(str(run_id or ""), str(call_id or ""))
    token = _CURRENT.set(ctx)
    try:
        yield ctx
    finally:
        _CURRENT.reset(token)


def current_tool_execution() -> ToolExecution | None:
    """返回当前工具调用的执行上下文；不在工具调用内时为 None。"""
    return _CURRENT.get()
