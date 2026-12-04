"""计划级“零写入”护栏。

只读探索/测试可能把计划跑完，但主 agent 没有改过任何代码文件；旧行为会直接
进入 respond，模型很容易把“诊断完”或“写了一份报告”说成“做完了”。这里在
收尾前补一个确定性的实现步，强制再给 act 一次明确的写源码机会。

只补一次（`write_gate_nudged`），不改变审批/路径守卫；是否真的写仍由 act 和
工具层决定。它也覆盖“探索把本轮工具轮次吃光、还没落笔”的情况：会重置
per-step 的 `budget_exhausted`/`tool_rounds`，但全局 token 与墙钟仍由
BudgetGuard / run_deadline 约束。

补步期间会打开 `require_code_write`：tools 拒绝写报告/文档等非代码文件，
直到 `code_dirty=True` 才释放。这样“被强行补一步”也不能拿报告冒充实现。
"""

from __future__ import annotations

from typing import Any

from ubismart.graph.plan import IMPLEMENT, UNKNOWN
from ubismart.graph.state import AgentState

ENSURE_WRITE_STEP = (
    "立即实现：本轮还没有修改任何源码文件。"
    "请使用 file_write / file_edit 完成用户要求且尚未落地的代码改动；"
    "不要只做分析、只跑测试、只改缓存或只写报告/文档。"
)


def ensure_write(state: AgentState) -> dict[str, Any]:
    """在计划末尾补一个 implement 步，并重置本步的工具轮次。

    读 `plan`/`plan_kinds`（并把可能缺失的尾部 kind 补齐为 unknown）；
    写新的 `plan`/`plan_kinds`、把 `step_idx` 指向新步，并重置 per-step 的
    轮次与修复预算。同时置 `require_code_write=True` / `write_expected=True` /
    `write_gate_nudged=True`：补步期间 tools 拒绝非代码写入，直到 `code_dirty`
    为真才释放。旧步骤的验证/审查结果被清空，避免为这次实现背书。
    """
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
        # 给新增实现步一份新的 per-step 工具预算；全局 token/墙钟仍由
        # BudgetGuard / run_deadline 管，不会被这里重置。
        "budget_exhausted": False,
        # 硬性闸门：这一步只能写源码/配置，报告/文档会被 tools 拒绝。
        "require_code_write": True,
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
