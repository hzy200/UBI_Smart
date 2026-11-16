"""planner 节点：把用户请求拆成有序子任务。

结构化输出走 pydantic 校验 + 重试；即使模型反复给不出合法结果，也降级为
「整个请求当成一步」，保证图不会因为规划失败而中断。

**降级必须可见。** 早先的实现把降级伪装成一次正常规划，于是多步工作流悄悄
退化成单步，而 `PlanCreated` 看上去完全正常 —— 只有翻审计才发现每次的计划
都是请求原文（见 llm/deepseek.py 里关于 json_mode 的注释）。
因此降级时写 `plan_degraded=True`，由事件层与前端明确告知。

与 act / respond 一致，这里是 **async 节点**（`ainvoke`），理由同上：
同步调用在异步图里会被丢进线程池，取消信号传不进去。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field

from ubismart.graph.plan import (
    EXPLORE,
    IMPLEMENT,
    UNKNOWN,
    VERIFY,
    PlanStepModel,
    align_kinds,
)
from ubismart.graph.state import AgentState
from ubismart.llm.context import ContextBudget
from ubismart.llm.deepseek import with_json_output
from ubismart.llm.prompts import (
    PLANNER_DELEGATION_NOTE,
    PLANNER_PERMISSION_READONLY,
    PLANNER_PERMISSION_WRITE,
    PLANNER_PROMPT,
    format_memory_note,
)
from ubismart.protocol.messages import last_human_text
from ubismart.session.recovery import retry_async


class TaskPlan(BaseModel):
    """规划结果。"""

    steps: list[PlanStepModel] = Field(
        default_factory=list,
        description="有序子任务列表，每项含 text 与 kind",
    )


_HANDOFF_ROLE_KINDS = {
    "implement": IMPLEMENT,
    "test": VERIFY,
    "explore": EXPLORE,
    "review": EXPLORE,
    "document": EXPLORE,
    "vision": EXPLORE,
    "author": EXPLORE,
}


def plan_from_handoff(
    state: AgentState, *, max_steps: int, allow_write: bool = False
) -> tuple[list[str], list[str]] | None:
    """把编排 handoff 确定性映射成主图计划。

    fan-in 已经产出带 role/status/merged 的任务级交接；只要每个任务都能
    映射、且步数不超过 `max_steps`，就不必再问一次 planner 模型。返回
    `None` 表示映射不完整，调用方回退到原 planner。

    `allow_write` 为真、workflow 是 `parallel_readonly`、且 handoff 里没有任何
    implement 任务时，必须返回 `None`：只读 worker 只收集事实，主 agent 仍需
    实现。若走快捷映射，主计划会全是 explore/review 步骤，而 nudge 只对
    implement 步生效 —— 模型会把「诊断完」当成「做完了」。回退给 LLM planner
    才能基于 worker_context 规划真正的实现步骤。

    步数上限与 LLM 规划一致，因此 `estimate_recursion_limit` 的推导仍然成立。
    """
    handoff = state.get("orchestration_handoff")
    if not isinstance(handoff, dict):
        return None
    tasks = handoff.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return None
    roles: list[str] = []
    for task in tasks:
        if not isinstance(task, dict):
            return None
        roles.append(str(task.get("role") or "").strip().lower())
    if (
        allow_write
        and str(state.get("workflow") or "") == "parallel_readonly"
        and "implement" not in roles
    ):
        return None
    steps: list[str] = []
    kinds: list[str] = []
    for task in tasks:
        if not isinstance(task, dict):
            return None
        role = str(task.get("role") or "").strip().lower()
        status = str(task.get("status") or "").strip().lower()
        kind = _HANDOFF_ROLE_KINDS.get(role)
        if kind is None or status not in {
            "success",
            "partial",
            "failed",
            "blocked",
            "cancelled",
        }:
            return None
        task_id = str(task.get("task_id") or "").strip()
        goal = str(task.get("goal") or "").strip()
        merged = bool(task.get("merged"))
        # 已完成且已合并的实现任务、以及成功的只读任务，事实都已经在
        # worker_context 里，不再占计划步。
        if status == "success" and (role != "implement" or merged):
            continue
        if status == "cancelled":
            continue
        if role == "implement":
            action = (
                "修复"
                if status in {"partial", "failed", "blocked"}
                else "完成"
            )
            text = f"{action}编排任务 {task_id}：{goal or task_id}"
            if status != "success":
                text += f"（上次状态：{status}）"
            steps.append(text)
            kinds.append(IMPLEMENT)
        else:
            action = (
                "补充" if status in {"partial", "failed", "blocked"}
                else "执行"
            )
            steps.append(f"{action}{role}任务 {task_id}：{goal or task_id}")
            kinds.append(kind)
    if state.get("pending_verification"):
        steps.append("验证编排合并结果：运行相关测试/构建并确认没有回归")
        kinds.append(VERIFY)
    if not steps:
        # 编排已完成：主 agent 仍需收尾；只读步骤不会逼出无意义改动。
        steps.append("汇总编排结果并回答用户")
        kinds.append(EXPLORE)
    if len(steps) > max(1, int(max_steps)):
        return None
    return steps, kinds


def _plan_delta(
    state: AgentState,
    steps: list[str],
    kinds: list[str],
    *,
    degraded: bool,
    retry_events: list[dict[str, Any]],
) -> dict[str, Any]:
    aligned_kinds = align_kinds(steps, kinds)
    return {
        "plan": steps,
        "plan_kinds": aligned_kinds,
        "plan_degraded": degraded,
        "plan_version": int(state.get("plan_version", 0) or 0) + 1,
        "transient_retries": len(retry_events),
        "step_idx": 0,
        # 两个重规划额度都是整个任务的，开局归零
        "replan_count": 0,
        "tweak_count": 0,
        # 子智能体委派次数同样是任务级的（不是每步）
        "delegate_calls": 0,
        "tool_rounds": 0,
        "budget_exhausted": False,
        # 编排合并过补丁时 run_dirty=True：主 agent 的第一步必须被视为
        # 「有改动」，否则 verify/review 都会因 dirty=False 短路，合并进来的
        # 代码就绕过了两道质量关。direct 新 run 的 run_dirty 由 runtime 重置
        # 为 False，行为不变。
        "dirty": bool(state.get("run_dirty")),
        # run_dirty 是**整轮**的：orchestrator 合并写 worker 的补丁后会置 True，
        # planner 不能把它清掉（新一轮由 runtime.run 的 inputs 重置）。
        # file_dirty 只在文件内容工具/已合并补丁时置位；replan 同样不能清掉，
        # 否则后续 shell 缓存变动会重新污染“源码是否改过”的判断。
        "file_dirty": bool(state.get("file_dirty"))
        or bool(state.get("pending_verification")),
        # 计划可以变，但“任务需要写代码”这件事不能因为 replan 删掉实现步就消失。
        # 已合并的编排补丁同样说明本轮是写任务。
        "write_expected": bool(state.get("write_expected"))
        or bool(state.get("pending_verification"))
        or IMPLEMENT in aligned_kinds,
        "empty_step_nudged": False,
        "verification": {},
        "review": {},
        # 水位线是**整轮**的：新的一轮开始，之前审过的留底都不算数了。
        # 只有这里归零，advance / repair 都不许碰它（详见 graph/state.py）。
        "review_watermark": "",
        "retry": 0,
        "same_failure_count": 0,
        "last_failure_signature": "",
        "review_same_failure_count": 0,
        "review_failure_signature": "",
        "last_verification": {},
    }


def make_planner_node(
    llm: BaseChatModel,
    *,
    max_steps: int,
    allow_write: bool,
    delegate_enabled: bool = False,
    retry_attempts: int = 3,
    retry_base_delay: float = 1.0,
    retry_max_delay: float = 30.0,
    retry_max_total_wait: float = 60.0,
    context_budget: ContextBudget | None = None,
) -> Callable[[AgentState, RunnableConfig], Awaitable[dict[str, Any]]]:
    structured = with_json_output(llm, TaskPlan).with_retry(stop_after_attempt=3)
    permission_note = (
        PLANNER_PERMISSION_WRITE if allow_write else PLANNER_PERMISSION_READONLY
    )

    async def plan(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        request = last_human_text(state["messages"])
        worker_context = str(state.get("worker_context") or "").strip()
        if (
            worker_context
            and context_budget is not None
            and context_budget.max_chars > 0
        ):
            worker_context = worker_context[: context_budget.max_chars]
        # 编排 handoff 能完整映射时，跳过 planner 的结构化 LLM 调用。
        direct = plan_from_handoff(
            state, max_steps=max_steps, allow_write=allow_write
        )
        if direct is not None:
            steps, kinds = direct
            return _plan_delta(
                state, steps, kinds, degraded=False, retry_events=[]
            )
        degraded = False
        retry_events: list[dict[str, Any]] = []
        # 委派提示依赖本次运行的仓库规模策略，所以按调用时组装。
        delegation_note = (
            PLANNER_DELEGATION_NOTE
            if delegate_enabled and state.get("delegation_allowed", True)
            else ""
        )
        prompt = PLANNER_PROMPT.format(
            max_steps=max_steps,
            permission_note=permission_note,
            delegation_note=delegation_note,
        )
        if worker_context:
            # 放在系统提示而不是拼进 user request：worker 结论是已确认事实，
            # 不是用户的新指令；也避免模型把它当成待办再探索一遍。
            prompt += (
                "\n\n编排器 worker 汇总（已确认的只读事实）：\n"
                f"{worker_context}\n"
                "直接据此规划与实现，不要重复探索这些内容。"
            )
        recovery_notice = str(state.get("recovery_notice") or "").strip()
        if recovery_notice:
            prompt += f"\n\n上次运行中断的恢复提示：\n{recovery_notice}"
        prompt += format_memory_note(state.get("memories"))
        try:
            result = await retry_async(
                lambda: structured.ainvoke(
                    [
                        SystemMessage(content=prompt),
                        HumanMessage(content=request),
                    ],
                    config,
                ),
                attempts=retry_attempts,
                base_delay=retry_base_delay,
                max_delay=retry_max_delay,
                max_total_wait=retry_max_total_wait,
                on_retry=retry_events.append,
                label="planner",
            )
            parsed = [
                (step.text.strip(), step.kind)
                for step in (result.steps or [])
                if step.text and step.text.strip()
            ][:max_steps]
            steps = [text for text, _kind in parsed]
            kinds = [kind for _text, kind in parsed]
        except Exception:  # noqa: BLE001 - 规划失败不能拖垮整张图
            steps = []
            kinds = []
            degraded = True

        if not steps:
            steps = [request or "完成用户请求"]
            # 降级计划不知道任务类型：用 unknown 保留原有的宽松行为，
            # 避免把只读问答误判成「必须改文件」。
            kinds = [UNKNOWN]
            # 模型给了合法 JSON 但 steps 为空，同样是「没规划出来」，
            # 与抛异常走的是同一条降级路径，也要如实标记。
            degraded = True

        return _plan_delta(
            state,
            steps,
            kinds,
            degraded=degraded,
            retry_events=retry_events,
        )

    return plan
