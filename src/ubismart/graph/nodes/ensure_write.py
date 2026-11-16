"""计划级“零写入”护栏。

只读探索/测试可能把计划跑完，但主 agent 一次文件工具都没调用；旧行为会直接
进入 respond，模型很容易把“诊断完”说成“做完了”。这里在收尾前补一个确定性的
实现步，强制再给 act 一次明确的写文件机会。

只补一次（`write_gate_nudged`），不改变审批/路径守卫；是否真的写仍由 act 和
工具层决定。
"""

from __future__ import annotations

from typing import Any

from ubismart.graph.plan import IMPLEMENT, UNKNOWN
from ubismart.graph.state import AgentState

ENSURE_WRITE_STEP = (
    "立即实现：本轮还没有通过文件工具修改任何文件。"
    "请使用 file_write / file_edit 完成用户要求且尚未落地的代码改动；"
    "不要只做分析、只跑测试或只改缓存。"
)


def ensure_write(state: AgentState) -> dict[str, Any]:
    """在计划末尾补一个 implement 步，并重置本步的工具轮次。"""
    plan = list(state.get("plan") or [])
    kinds = list(state.get("plan_kinds") or [])
    # 正常情况下 plan/kinds 逐项对齐；旧 checkpoint 可能缺尾部 kind。
    while len(kinds) < len(plan):
        kinds.append(UNKNOWN)
    plan.append(ENSURE_WRITE_STEP)
    kinds.append(IMPLEMENT)
    return {
        "plan": plan,
        "plan_kinds": kinds,
        "step_idx": len(plan) - 1,
        "dirty": False,
        "write_expected": True,
        "write_gate_nudged": True,
        # 这一步只给一次明确机会；不再触发旧的 per-step nudge 循环。
        "empty_step_nudged": True,
        "tool_rounds": 0,
        "permission_denials": 0,
        "retry": 0,
        # 之前步骤的验证/审查不能为这次新增实现背书。
        "verification": None,
        "review": None,
        "last_verification": False,
    }
