"""advance 节点：把指针推进到下一个子任务，并重置该步的工具轮次预算。"""

from __future__ import annotations

from typing import Any

from ubismart.graph.state import AgentState


def advance(state: AgentState) -> dict[str, Any]:
    """推进到下一个子任务，并重置所有“每步”生命周期的字段。

    读 `step_idx` 与若干每步状态；写 `step_idx+1`、清空 `tool_rounds` /
    `dirty` / `verification` / `review` / `retry` 等。**刻意不清
    `review_watermark`**：水位线记的是已审快照，跨步骤保留才能避免每步重审
    之前所有改动（见 graph/state.py 与 ARCHITECTURE §6 不变量 19）。
    计划走完时由路由依据 `step_idx` 判定进入收尾。
    """
    return {
        "step_idx": state.get("step_idx", 0) + 1,
        "tool_rounds": 0,
        "budget_exhausted": False,
        # 每步的「改过东西没」独立计算，否则一步改过之后每步都会跑验证
        "dirty": False,
        "empty_step_nudged": False,
        "verification": {},
        # 两道质量关的结果都按步清空：上一步的失败不该影响下一步的判断。
        # **review_watermark 不在这里清** —— 它跨步骤保留、只在整轮开始时归零，
        # 否则每一步都会重审前面所有步骤的改动（见 graph/state.py 的说明）。
        "review": {},
        # 修复预算按步计算，逐步重置
        "retry": 0,
        # 新步骤的失败签名与上一步无关
        "same_failure_count": 0,
        "last_failure_signature": "",
        "review_same_failure_count": 0,
        "review_failure_signature": "",
        "last_verification": {},
    }
