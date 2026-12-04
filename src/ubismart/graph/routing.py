"""条件边：主图与编排子图的纯函数路由。

这里的每个函数只读状态、返回下一个节点名：**无 I/O、无副作用、无时间依赖**，
因而能逐分支单测（`tests/unit/test_routing.py`）。节点不认识彼此，三大机制靠
这些纯函数正交地拼起来。

一条隐含不变量：**每一跳只看自己那道关**（ARCHITECTURE 不变量 20）。例如
`route_after_verify` 只看 verification、不看 review，`route_after_review` 反之；
两边都看会让陈旧的审查阻断把刚通过的验证直接打回 repair，审查于是再不重跑。
"""

from __future__ import annotations

from collections.abc import Callable

from langchain_core.messages import ToolMessage

from ubismart.graph.plan import (
    EXPLORE,
    IMPLEMENT,
    current_step_kind,
)
from ubismart.graph.plan import (
    VERIFY as VERIFY_KIND,
)
from ubismart.graph.state import AgentState

ACT = "act"
APPROVE = "approval_gate"
TOOLS = "tools"
VERIFY = "verify"
REVIEW = "review"
NUDGE = "nudge"
REPAIR = "repair"
ADVANCE = "advance"
REPLAN = "replan"
RESPOND = "respond"
ENSURE_WRITE = "ensure_write"

# Phase 3D：steering 消费点与编排节点名
STEERING_PLAN = "steering_plan"
STEERING_DISPATCH = "steering_dispatch"
STEERING_STEP = "steering_step"
STEERING_CANCEL = "steering_cancel"
STEERING_FINAL = "steering_final"
WRITE_GATE = "write_gate"
PLAN_TASKS = "plan_tasks"
SYNTHESIZE = "synthesize"
PLAN_PREVIEW = "plan_preview"
# RFC-0008：verify 失败后的有界编排修复轮
ORCHESTRATOR_FIX = "orchestrator_fix"


def has_more_steps(state: AgentState) -> bool:
    """advance 之前问：后面还有没有步骤（决定步进还是收尾）。"""
    plan = state.get("plan") or []
    return state.get("step_idx", 0) + 1 < len(plan)


def has_current_step(state: AgentState) -> bool:
    """当前 step_idx 是否还指向一个真实存在的步骤。

    与 `has_more_steps` 的差别在**求值时机**：后者用于 advance 之前（"后面还有吗"），
    本函数用于 advance 之后（"现在这一步还在吗"）。replan 可以把剩余步骤全部取消
    —— 工作已经被做完了 —— 这时就该直接去收尾，而不是让 act 去做一个不存在的步骤。
    """
    plan = state.get("plan") or []
    return state.get("step_idx", 0) < len(plan)


def route_after_planner(state: AgentState) -> str:
    """planner 之后去哪。

    `plan_only` 只展示计划：直接进收尾节点，不执行 act、不调第二次模型。
    计划里报出会阻断执行的歧义/错误前提时，也先收尾向用户澄清，不“先跑跑看”。
    """
    if state.get("plan_only"):
        return PLAN_PREVIEW
    if state.get("contract_unknowns"):
        return RESPOND
    return ACT


def route_after_replan(state: AgentState) -> str:
    """重规划之后去哪。"""
    return ACT if has_current_step(state) else RESPOND


def make_route_after_steering_final(
    *, allow_write: bool
) -> Callable[[AgentState], str]:
    """收尾前检查：计划含 implement 但整轮没有文件工具改动。

    只读探索/测试可能把计划跑完，但主 agent 一次 file_write/file_edit 都没调用；
    旧路径会直接进 respond，模型容易把“诊断完”说成“做完了”。这里给它一次
    确定性的补实现机会（`ensure_write`），并且只用 `file_dirty` 判定，
    不会被 pytest/清缓存产生的 `run_dirty` 骗过去。
    """

    def route_after_steering_final(state: AgentState) -> str:
        """根据计划与写脏状态决定收尾前是否补一次实现。"""
        if not allow_write:
            return RESPOND
        if state.get("steering_cancelled") or state.get("plan_only"):
            return RESPOND
        if state.get("loop_abort") or state.get("write_gate_nudged"):
            return RESPOND
        # budget_exhausted 不在这里硬停：它多半是“探索把本轮工具轮次吃光，
        # 还没落笔”。ensure_write 会重置 tool_rounds 并清掉该标志，且只补一次；
        # 这是最后一个有界实现机会，不能被 per-step 预算提前挡掉。
        # 契约待澄清/计划评审失败时先问用户，不能趁机写代码。
        if state.get("contract_unknowns") or state.get("plan_review_failed"):
            return RESPOND
        code_dirty = state.get("code_dirty")
        if code_dirty is None:
            # 旧 checkpoint 没有 code_dirty 时，先退到 file_dirty；
            # 再没有就沿用更旧的 run_dirty 保守判定。
            code_dirty = state.get("file_dirty")
        if code_dirty is None:
            code_dirty = state.get("run_dirty", False)
        if code_dirty:
            return RESPOND
        kinds = state.get("plan_kinds") or []
        # replan 可能把剩余 implement 步删掉；write_expected 记住“任务本来要写代码”，
        # 不能只看当前 plan_kinds，否则护栏会被一次重规划绕过。
        if not state.get("write_expected") and IMPLEMENT not in kinds:
            return RESPOND
        if not (state.get("plan") or []):
            return RESPOND
        return ENSURE_WRITE

    return route_after_steering_final


# --------------------------------------------------------------------------
# Phase 3D：steering 消费之后的路由
# --------------------------------------------------------------------------

def route_after_steering_plan(state: AgentState) -> str:
    """任务图刚生成：取消/契约待澄清/评审失败都直接去汇总。

    取消必须在这里截断：scheduler 只轮询队列里的 cancel，而 cancel 已经被
    steering_plan 消费掉；若继续进入 scheduler，同批追加的任务仍会被派发。
    契约未知项与计划评审失败同理：宁可这一轮不执行，也不要"先跑跑看"。
    """
    if state.get("steering_cancelled"):
        return SYNTHESIZE
    if state.get("contract_unknowns") or state.get("plan_review_failed"):
        return SYNTHESIZE
    # 计划刚生成就收到 patch/replan：契约已变，先把任务图重建一次再派发。
    if state.get("steering_replan"):
        return PLAN_TASKS
    return WRITE_GATE


def route_after_steering_step(state: AgentState) -> str:
    """direct 模式一步之后：取消直接收尾，否则照常重规划。"""
    return RESPOND if state.get("steering_cancelled") else REPLAN


def route_after_steering_cancel(state: AgentState) -> str:
    """act/tools 之间的取消检查点之后去哪。

    同一个节点会被两条边进入：
    - act → steering_cancel：有 tool_calls 去审批，没有则去验证；
    - tools → steering_cancel：最后一条是 ToolMessage，回到 act。

    取消优先于两者：直接收尾，不再执行后续工具或模型调用。
    """
    if state.get("steering_cancelled"):
        return STEERING_FINAL
    last = state["messages"][-1]
    if isinstance(last, ToolMessage):
        return ACT
    return route_after_act(state)


def route_after_synthesize(state: AgentState) -> str:
    """编排结束后去哪。

    - 取消：直接收尾；
    - 契约待澄清/计划评审失败：直接收尾并向用户提问，不进入 planner；
    - 修复轮：直接回到 verify，避免 planner 重新规划整个请求；
    - 正常编排：交给主 agent 规划/实现。
    """
    if state.get("steering_cancelled"):
        return STEERING_FINAL
    if state.get("contract_unknowns") or state.get("plan_review_failed"):
        # 仍走 steering_final：收尾前消费取消/暂停，避免"要澄清但用户已取消"
        # 这种竞态绕过最后一个干预点。
        return STEERING_FINAL
    if state.get("orchestrator_fix_mode"):
        return VERIFY
    return "planner"


def route_after_act(state: AgentState) -> str:
    """act 之后去哪。

    这里可以直接信任「有 tool_calls 就一定有预算」，因为 act 在超预算时
    不会产出 tool_calls（见 nodes/act.py 的不变量说明），所以不会出现
    待应答的 tool_calls 被丢在历史里的情况。

    有工具调用时先进 approval_gate 而不是直接进 tools —— 审批是工具执行的
    前置关卡，任何调用都绕不过去。一步做完了则先过 verify。
    """
    last = state["messages"][-1]
    if getattr(last, "tool_calls", None):
        return APPROVE
    return VERIFY


def make_route_after_verify(
    max_repair_rounds: int,
    *,
    max_same_failures: int = 2,
    max_orchestrator_fix_rounds: int = 0,
) -> Callable[[AgentState], str]:
    """验证之后去哪。

    失败时的分支就是「失败驱动的修复循环」：

        还有预算 → repair（带着结构化错误重来）
        预算耗尽 → replan（换一种做法再试；它也改不动才收尾）

    重试上限是硬性的。没有上限的自动修复会变成一个烧 token 的无限循环，
    而且用户永远拿不到「我试过了但没修好」这个结论。replan 同样有硬性上限，
    所以「换做法 → 又失败」也不会无限循环下去。

    验证**通过之后**进 review 而不是直接 advance：测试通过 ≠ 代码正确，
    第二道关在 `nodes/review.py`。

    **这一跳只看验证，不看审查**（反过来 review 那一跳也只看审查）。
    两边都看会出一个很隐蔽的错：`repair` 刻意不清 `review`（act 要靠它知道该改
    什么），于是"验证失败 → repair → 再验证通过"这条路上，上一轮的审查阻断还
    留在 state 里 —— 把它算进来的话，验证刚通过就被直接打回 repair，
    **审查再也不会重跑**，等于上一轮修复有没有解决问题没人确认。
    """

    def route_after_verify(state: AgentState) -> str:
        """仅按验证状态决定下一跳（repair/replan/respond）。"""
        verification_status = (state.get("verification") or {}).get("status")
        # 验证环境异常不是语义失败：repair 修不了坏掉的执行环境。
        # 如实收尾，让用户看到「没验证」而不是假装通过或反复重试。
        if verification_status == "error":
            return RESPOND
        if verification_status == "failed":
            # 编排合并结果的验证失败：先给 orchestrator 一次有界修复机会。
            # 轮数、eligible 与取消三者的判定都必须在进入前完成。
            if (
                max_orchestrator_fix_rounds > 0
                and state.get("orchestrator_fix_eligible")
                and not state.get("steering_cancelled")
                and int(state.get("orchestrator_fix_rounds_used", 0))
                < max_orchestrator_fix_rounds
            ):
                return ORCHESTRATOR_FIX
            # 连续出现同一失败签名 = 原地打转。继续 repair 只会重复同一类修改，
            # 直接换做法（replan）；replan 也有硬上限，最终会如实收尾。
            if state.get("same_failure_count", 0) >= max_same_failures:
                return REPLAN
            if state.get("retry", 0) < max_repair_rounds:
                return REPAIR
            # 修不动了，但还没到放弃的时候：先让 replan 看看能不能换个做法。
            # 它若也没辙，会把剩余步骤砍掉，再由 route_after_replan 送去收尾。
            return REPLAN
        # 工具轮次耗尽、且这一步一个改动都没产生：多半是卡住了。
        # 不静默跳到下一步，停下来让收尾如实说明，而不是假装这步已完成。
        if state.get("budget_exhausted") and not state.get("dirty"):
            return RESPOND
        return REVIEW

    return route_after_verify


def make_route_after_review(
    max_repair_rounds: int,
    *,
    nudge_empty_steps: bool = True,
    max_same_failures: int = 2,
) -> Callable[[AgentState], str]:
    """审查之后去哪。

    审查的阻断与验证的失败走**同一条出口**（repair，额度耗尽则 replan）：
    对这一步来说它们的含义相同 —— 东西做出来了，但不合格。

    `nudge_empty_steps` 关掉时行为与本轮之前完全一致（给现有基线留一条可比的路）。
    """

    def route_after_review(state: AgentState) -> str:
        """仅按审查状态决定下一跳（repair/replan/respond）。"""
        if (state.get("review") or {}).get("status") == "blocked":
            # 同一个审查问题连续出现两次：继续 repair 只会重复同一类修改，
            # 直接换做法。用独立计数器，避免被「验证通过」清零。
            if (
                int(state.get("review_same_failure_count", 0) or 0)
                >= max_same_failures
            ):
                return REPLAN
            if state.get("retry", 0) < max_repair_rounds:
                return REPAIR
            return REPLAN

        kind = current_step_kind(state)
        # 探索/验证步本来就不产生改动：`dirty=False` 是预期，不是"没做完"。
        # 这类步骤直接步进，不要浪费一次 nudge 预算。
        if kind in (EXPLORE, VERIFY_KIND):
            return ADVANCE if has_more_steps(state) else RESPOND

        # 实现步（或旧计划里的 unknown）**一个改动都没产生** —— 而 verify 与
        # review 都只在 `dirty` 时才跑，所以两者都短路通过，「只读了文件」和
        # 「做完了」在图上长得一样。给它一次重做的机会（见 nodes/nudge.py）。
        if nudge_empty_steps and not state.get("dirty") and not state.get("empty_step_nudged"):
            return NUDGE

        # 实现步给过机会仍然没写：只有**最后一步**才收尾；中间步可能是
        # 「前面的工作已经顺带做完了」，直接收尾会让后面的步骤永远没机会执行
        # （实测：卡在实现 1，报表/审批步骤从未运行）。最终验证步会把
        # 「其实没做完」抓出来。
        return ADVANCE if has_more_steps(state) else RESPOND

    return route_after_review
