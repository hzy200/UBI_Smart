"""执行上下文：op_id 只在 ContextVar 内传递，缺上下文时不进工具级回执。"""

from __future__ import annotations

from types import SimpleNamespace

from ubismart.execution.context import (
    current_tool_execution,
    tool_execution_context,
)
from ubismart.execution.sandbox_proxy import ExecutionSandbox


def test_context_is_absent_by_default_and_restored_after_exit() -> None:
    """上下文默认不存在；进入后可按 run/call 生成递增的 op_id；退出后彻底清空。"""
    assert current_tool_execution() is None
    with tool_execution_context("run-1", "call-1") as ctx:
        assert current_tool_execution() is ctx
        assert ctx.next_op_id() == "run-1:call-1:1"
        assert ctx.next_op_id() == "run-1:call-1:2"
    assert current_tool_execution() is None


def test_nested_context_restores_outer_scope() -> None:
    """嵌套上下文退出后必须恢复到外层作用域，op_id 序号各自独立计数。"""
    with tool_execution_context("outer", "c") as outer:
        with tool_execution_context("inner", "c") as inner:
            assert current_tool_execution() is inner
            inner.next_op_id()
        assert current_tool_execution() is outer
        assert outer.next_op_id() == "outer:c:1"


def test_proxy_without_context_uses_raw_execution() -> None:
    """探针/合并等无工具上下文的调用走 run_raw，不写工具级回执。"""
    calls: list[str] = []
    sentinel = object()

    class Service:
        """提供 run_raw 的执行服务桩。"""
        workspace = "/ws"
        workspace_kind = "sandbox"

        def run_raw(self, command: str, **_kwargs: object) -> object:
            """记录命令并返回哨兵对象。"""
            calls.append(command)
            return sentinel

    class Real:
        """仅提供 settings 的真实沙箱桩。"""
        settings = SimpleNamespace()

    proxy = ExecutionSandbox(Real(), Service())
    assert proxy.run("echo hi") is sentinel
    assert calls == ["echo hi"]
