"""编排入口与子图内部条件边。

这里是纯函数路由：只读状态字段、返回下一个节点名，不产生副作用、不
调用模型。`route_entry` 决定是否进入编排子图；`route_after_select` 在子图
内部按工作流模板决定继续 `plan_tasks` 还是回落到主 agent 的 `planner`。
"""

from __future__ import annotations

from typing import Any


def route_entry(state: dict[str, Any]) -> str:
    """入口条件边：编排模式进 `survey`，否则回主图 `planner`（direct 路径）。"""
    return "survey" if state.get("execution_mode") == "orchestrated" else "planner"


def route_after_select(state: dict[str, Any]) -> str:
    """`select_workflow` 之后的条件边。

    需要任务图（并行只读 / 实现 / 文档 / 架构变更）时进入 `plan_tasks`；
    `direct` 等其它模板直接结束子图，父图继续原 planner 路径。
    """
    return (
        "plan_tasks"
        if state.get("workflow")
        in {
            "parallel_readonly",
            "orchestrated_implement",
            "document_pipeline",
            "architecture_change",
        }
        else "planner"
    )
