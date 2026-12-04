"""图包。

`build_graph` 用惰性导入：orchestrator / graph.state 等子模块在导入期不应
反向拉起整个 build（会与 `graph.build -> orchestrator -> graph.state` 形成环）。
"""

from ubismart.graph.state import AgentState

__all__ = ["AgentState", "build_graph"]


def __getattr__(name: str):
    """按需暴露 `build_graph`，避免导入期成环。

    只有 `build_graph` 走惰性导入；其余未知属性按模块协议抛 `AttributeError`，
    保持与普通包一致的 `from ubismart.graph import ...` 失败行为。
    """
    if name == "build_graph":
        from ubismart.graph.build import build_graph

        return build_graph
    raise AttributeError(name)
