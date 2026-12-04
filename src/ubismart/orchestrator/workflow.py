"""动态工作流选择（Phase 3A）。

规则优先，规则不确定时才问模型；两者都失败时退回 `direct`。模型只能在
预置模板里选，不能自由发明工作流。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field

from ubismart.config import Settings
from ubismart.graph.state import AgentState
from ubismart.llm.deepseek import with_json_output
from ubismart.llm.prompts import scenario_prompt_for
from ubismart.orchestrator.contracts import (
    TaskContract,
    TaskSpec,
    WorkflowDecision,
)
from ubismart.orchestrator.parallelism import (
    dedupe_readonly_tasks,
    worth_parallelizing,
)
from ubismart.orchestrator.state import request_of
from ubismart.orchestrator.survey import compact_repo_summary
from ubismart.orchestrator.workflow_builder import build_dynamic_plan
from ubismart.scenarios import get_profile, profile_ids
from ubismart.session.recovery import retry_async


class WorkflowPlan(BaseModel):
    """工作流选择 + 任务图一次返回，避免模糊请求付两次 LLM 往返。"""

    workflow: Literal[
        "direct",
        "parallel_readonly",
        "orchestrated_implement",
        "document_pipeline",
        "architecture_change",
    ] = "direct"
    reason: str = ""
    # 仅在 AGENT_SCENARIO_LLM_RESOLVE 开启时采纳；未知值回退 general。
    scenario: str = "general"
    contract: TaskContract | None = None
    tasks: list[TaskSpec] = Field(default_factory=list)
    degraded: bool = False

# 明确的「多交付物/多区域」信号：命中时不必再问模型。
_MULTI_HINTS = (
    "同时",
    "分别",
    "各自",
    "多个",
    "两个",
    "两件",
    "三个",
    "两条",
    "一起",
    "多条",
    "另外",
    "各加",
    "各修",
    "都要",
)

_DOCUMENT_HINTS = (
    "pdf",
    "word",
    "docx",
    "excel",
    "xlsx",
    "xls",
    "ppt",
    "pptx",
    "markdown",
    "文档",
    "报告",
    "提炼",
    "总结",
    "归纳",
    "图片",
    "图像",
    "截图",
    "扫描件",
    "表格",
)

WORKFLOW_PROMPT = """\
你是编码智能体的编排器。根据用户请求和仓库画像，在四种工作流中选择：

- `direct`：单 agent 直接执行。适合单点修改、单一功能线、小范围任务。
- `parallel_readonly`：先生成 2–4 个只读子任务（explore/test/review），并发收集
  事实，再把汇总交给主 agent 实现。适合跨多个模块、需要同时定位多处、或有多个
  独立交付物的任务。
- `orchestrated_implement`：生成多个**互相独立**的 implement 任务，各自在 git
  worktree 中并发修改，最后由宿主合并补丁。仅在写编排已开启、工作区是干净的
  git 仓库、且任务能拆成**写范围不重叠**的独立块时选择。
- `document_pipeline`：阅读 PDF/Office/图片，按文档并行提取，再用 author 写报告。
  适用于上传了文档/图片、或请求明确要求提炼/总结/撰写报告。写权限不可用时
  仍可运行，只是不生成报告文件。

判断要保守：如果一条功能线是连贯的、改几个文件就能完成，选 `direct`；
只有确实能拆成互不依赖的区域时才选并行模板。写任务之间不能有依赖，
write_scope 不能重叠。

只输出 JSON：
{"workflow": "direct|parallel_readonly|orchestrated_implement|document_pipeline",
 "reason": "一句话"}
"""


def rule_workflow(
    request: str,
    summary: dict[str, Any],
    settings: Settings,
    *,
    write_available: bool = False,
) -> WorkflowDecision | None:
    """返回确定性的选择；None 表示规则不确定，交给模型。"""
    lowered = request.lower()
    uploads = [str(item) for item in (summary.get("uploads") or [])]
    pipeline_enabled = bool(
        getattr(settings, "document_pipeline_enabled", True)
    )
    if pipeline_enabled and (
        uploads or any(hint in lowered for hint in _DOCUMENT_HINTS)
    ):
        return WorkflowDecision(
            workflow="document_pipeline",
            reason=(
                "请求涉及文档/图片阅读或报告撰写"
                + (f"（本会话有 {len(uploads)} 个上传）" if uploads else "")
            ),
        )
    file_count = int(summary.get("file_count") or 0)
    if not file_count or file_count < settings.orchestrator_min_files:
        return WorkflowDecision(
            workflow="direct",
            reason=f"仓库只有 {file_count or '未知'} 个文件，直接执行更便宜",
        )
    if any(hint in request for hint in _MULTI_HINTS):
        if write_available:
            return WorkflowDecision(
                workflow="orchestrated_implement",
                reason="请求里有多个独立交付物，且写编排可用",
            )
        return WorkflowDecision(
            workflow="parallel_readonly",
            reason="请求里出现多个独立交付物/区域",
        )
    return None


_FORCED_WORKFLOWS = frozenset(
    {
        "direct",
        "parallel_readonly",
        "orchestrated_implement",
        "document_pipeline",
        "architecture_change",
    }
)


def _write_available(
    state: AgentState, summary: dict[str, Any], settings: Settings,
    allow_write: bool,
) -> bool:
    """写编排是否可用：开关 + 会话 --write + git 仓库根 + (干净或修复轮)。"""
    fix_mode = bool(state.get("orchestrator_fix_mode"))
    return bool(
        settings.orchestrator_write_enabled
        and allow_write
        and summary.get("git")
        and summary.get("git_root")
        and (summary.get("git_clean") or fix_mode)
    )


def _forced_result(
    state: AgentState, write_available: bool
) -> dict[str, Any] | None:
    """修复轮强制工作流：合法时直接返回，写模板不可用则降级为只读并行。"""
    forced = str(state.get("force_workflow") or "").strip()
    if forced not in _FORCED_WORKFLOWS:
        return None
    if forced == "orchestrated_implement" and not write_available:
        forced = "parallel_readonly"
    return {
        "workflow": forced,
        "workflow_reason": "修复轮强制工作流",
        "prefetched_tasks": [],
        "prefetched_contract": {},
        "prefetched_degraded": False,
        "force_workflow": "",
        "transient_retries": 0,
    }


def _dynamic_result(
    request: str,
    summary: dict[str, Any],
    settings: Settings,
    write_available: bool,
) -> dict[str, Any] | None:
    """信号足够强时用动态图构建器直接出计划；否则返回 None 回退四模板。"""
    built = build_dynamic_plan(
        request,
        summary,
        settings,
        write_available=write_available,
    )
    if built is None:
        return None
    return {
        "workflow": built["workflow"],
        "workflow_reason": built["reason"],
        "prefetched_tasks": built["tasks"],
        "prefetched_contract": {},
        "prefetched_degraded": False,
        "force_workflow": "",
        "transient_retries": 0,
    }


def _plan_prompts(
    settings: Settings, write_available: bool
) -> tuple[str, str]:
    """拼出 (workflow 提示, 任务图提示)，按写能力/顺序写开关裁剪规则。"""
    # 规则不确定时一次调用同时拿到 workflow 和任务图，省掉
    # select → plan 的第二次 LLM 往返。
    from ubismart.orchestrator.plan import (
        _IMPLEMENT_ROLE_NOTES,
        _IMPLEMENT_RULES,
        _NO_SEQUENTIAL_WRITE_RULES,
        _READ_ONLY_ROLE_NOTES,
        _READ_ONLY_RULES,
        _SEQUENTIAL_WRITE_RULES,
        PLAN_TASKS_PROMPT,
    )

    write_rules = _READ_ONLY_RULES
    if write_available:
        write_rules = _IMPLEMENT_RULES + "\n" + (
            _SEQUENTIAL_WRITE_RULES
            if settings.orchestrator_sequential_writes
            else _NO_SEQUENTIAL_WRITE_RULES
        )
    task_prompt = PLAN_TASKS_PROMPT.format(
        max_tasks=settings.orchestrator_max_tasks,
        role_notes=(
            _IMPLEMENT_ROLE_NOTES if write_available else _READ_ONLY_ROLE_NOTES
        ),
        write_rules=write_rules,
    )
    workflow_prompt = WORKFLOW_PROMPT
    if settings.orchestrator_sequential_writes:
        workflow_prompt += (
            "\n写任务允许按 stage 分波：后一波 implement 可以依赖"
            " stage 更小的 implement；同一 stage 仍必须写范围不重叠"
            "且不能互相依赖。"
        )
    if settings.scenario_llm_resolve:
        allowed = [pid for pid in profile_ids() if pid != "network_lab"]
        workflow_prompt += (
            "\n另外输出 scenario 字段，从 "
            + "/".join(allowed)
            + " 中选一个；不确定时填 general。"
            "network_lab 只能由用户显式选择，不要自动填。"
        )
    return workflow_prompt, task_prompt


def _decision_body(
    *,
    request: str,
    session_brief: str,
    recovery_notice: str,
    summary: dict[str, Any],
    include_scenario: bool = False,
) -> str:
    """拼出一次选择的 HumanMessage 正文（请求/会话约束/恢复提示/仓库画像）。"""
    body = f"用户请求：{request}\n\n"
    if session_brief:
        body += (
            "之前轮次的会话约束（继续遵守）：\n"
            f"{session_brief}\n\n"
        )
    if recovery_notice:
        body += f"上次运行中断的恢复提示：\n{recovery_notice}\n\n"
    scenario_field = (
        ' "scenario": "general|research|enterprise|legacy|industrial|'
        'script|testing",' if include_scenario else ""
    )
    body += (
        f"仓库画像：{compact_repo_summary(summary)}\n\n"
        "请先选择 workflow，再给出验收契约与任务图。"
        "输出 JSON："
        '{"workflow": "direct|parallel_readonly|orchestrated_implement|document_pipeline",'
        f"{scenario_field}"
        ' "reason": "一句话", '
        ' "contract": {"goal": "...", "constraints": [], "acceptance": '
        '[{"rule": "...", "auto": true}], "known": {}, "unknown": [], '
        '"side_effects": []}, '
        ' "tasks": [...]}'
    )
    return body


async def _invoke_workflow_plan(
    structured: Any,
    *,
    prompt: str,
    body: str,
    config: RunnableConfig,
    settings: Settings,
    retry_events: list[dict[str, Any]],
) -> Any:
    """带重试地调用结构化 LLM；失败返回 None（选择失败不拖垮图）。"""
    try:
        return await retry_async(
            lambda: structured.ainvoke(
                [
                    SystemMessage(content=prompt),
                    HumanMessage(content=body),
                ],
                config,
            ),
            attempts=settings.retry_attempts,
            base_delay=settings.retry_base_delay_s,
            max_delay=settings.retry_max_delay_s,
            max_total_wait=settings.retry_max_total_wait_s,
            on_retry=retry_events.append,
            label="select_workflow",
        )
    except Exception:  # noqa: BLE001 - 选择失败不能拖垮图
        return None


def _decision_from_plan(
    plan: Any,
) -> tuple[
    WorkflowDecision | None,
    list[dict[str, Any]],
    bool,
    dict[str, Any],
]:
    """把 LLM 返回的 WorkflowPlan/WorkflowDecision 摊平成统一四元组。

    返回 `(decision, tasks, degraded, contract)`；无法识别时 decision 为 None，
    由调用方回退 direct。
    """
    if isinstance(plan, WorkflowPlan):
        return (
            WorkflowDecision(
                workflow=plan.workflow,
                reason=plan.reason,
                scenario=str(plan.scenario or ""),
            ),
            [task.model_dump() for task in plan.tasks],
            bool(plan.degraded),
            plan.contract.model_dump() if plan.contract is not None else {},
        )
    if isinstance(plan, WorkflowDecision):
        return plan, [], False, {}
    return None, [], False, {}


def _dedupe_prefetched(
    decision: WorkflowDecision, prefetched: list[dict[str, Any]]
) -> tuple[WorkflowDecision, list[dict[str, Any]]]:
    """预取任务去重，并在原因里标注去掉的重复只读任务数。"""
    # 预取任务先去重；完全相同的只读任务没有必要各跑一个 worker。
    if not prefetched:
        return decision, prefetched
    prefetched, deduped = dedupe_readonly_tasks(prefetched)
    if deduped:
        decision = WorkflowDecision(
            workflow=decision.workflow,
            reason=(
                f"{decision.reason}；去重只读任务 {len(deduped)} 个"
            ).strip("；"),
        )
    return decision, prefetched


def _collapse_serial_plan(
    decision: WorkflowDecision,
    prefetched: list[dict[str, Any]],
    settings: Settings,
) -> tuple[WorkflowDecision, list[dict[str, Any]]]:
    """并行收益不足（关键路径接近串行）时回退 direct 并清空预取任务。"""
    # 链式任务的并行收益接近 1：走 direct 更便宜，也不会更慢。
    if (
        decision.workflow == "parallel_readonly"
        and prefetched
        and not worth_parallelizing(
            prefetched, settings.orchestrator_min_parallel_gain
        )
    ):
        decision = WorkflowDecision(
            workflow="direct",
            reason=(
                f"并行收益不足（{len(prefetched)} 个任务的关键路径"
                f"接近串行），回退 direct"
            ),
        )
        prefetched = []
    return decision, prefetched


def _downgrade_write_plan(
    decision: WorkflowDecision,
    prefetched: list[dict[str, Any]],
    write_available: bool,
) -> tuple[WorkflowDecision, list[dict[str, Any]]]:
    """写能力不可用却选了写模板时，硬性降级为只读并行（防模型无视前置条件）。"""
    # 模型可能无视条件选择写模板；这里做硬性兜底。
    if decision.workflow == "orchestrated_implement" and not write_available:
        decision = WorkflowDecision(
            workflow="parallel_readonly",
            reason="写编排不可用，回退为只读并行",
        )
        prefetched = []
    return decision, prefetched


def make_select_workflow_node(
    llm: BaseChatModel, settings: Settings, *, allow_write: bool = False
) -> Callable[[AgentState, RunnableConfig], Awaitable[dict[str, Any]]]:
    """装配 select_workflow 节点：规则优先，必要时一次 LLM 同时选流与出图。

    返回的节点把结果写回 state 的 workflow / 预取任务 / 场景字段；所有回退
    （动态构建失败、规则不确定且 LLM 失败、写模板不可用）都收敛到安全默认。
    """
    # 重试统一由外层 retry_async 负责；内层再 with_retry 会乘出
    # 2 × retry_attempts 次调用，既不省时也不省钱。
    structured = with_json_output(llm, WorkflowPlan)

    async def select_workflow(
        state: AgentState, config: RunnableConfig
    ) -> dict[str, Any]:
        # 优先级：修复轮强制 → 动态图构建 → 确定性规则 → 一次 LLM 规划。
        """按重试/动态图/规则/LLM 的顺序选定工作流并返回状态增量。"""
        request = request_of(state)
        summary = state.get("repo_summary") or {}
        session_brief = str(state.get("session_brief") or "").strip()
        recovery_notice = str(state.get("recovery_notice") or "").strip()
        write_available = _write_available(
            state, summary, settings, allow_write
        )

        forced = _forced_result(state, write_available)
        if forced is not None:
            return forced

        dynamic = _dynamic_result(
            request, summary, settings, write_available
        )
        if dynamic is not None:
            return dynamic

        decision = rule_workflow(
            request, summary, settings, write_available=write_available
        )
        prefetched: list[dict[str, Any]] = []
        prefetched_contract: dict[str, Any] = {}
        prefetched_degraded = False
        retry_events: list[dict[str, Any]] = []

        if decision is None:
            workflow_prompt, task_prompt = _plan_prompts(
                settings, write_available
            )
            body = _decision_body(
                request=request,
                session_brief=session_brief,
                recovery_notice=recovery_notice,
                summary=summary,
                include_scenario=bool(settings.scenario_llm_resolve),
            )
            plan = await _invoke_workflow_plan(
                structured,
                prompt=workflow_prompt + "\n\n" + task_prompt,
                body=body,
                config=config,
                settings=settings,
                retry_events=retry_events,
            )
            (
                decision,
                prefetched,
                prefetched_degraded,
                prefetched_contract,
            ) = _decision_from_plan(plan)

        if decision is None:
            decision = WorkflowDecision(
                workflow="direct", reason="工作流选择失败，回退 direct"
            )

        decision, prefetched = _dedupe_prefetched(decision, prefetched)
        decision, prefetched = _collapse_serial_plan(
            decision, prefetched, settings
        )
        decision, prefetched = _downgrade_write_plan(
            decision, prefetched, write_available
        )

        result: dict[str, Any] = {
            "workflow": decision.workflow,
            "workflow_reason": decision.reason,
            "prefetched_tasks": prefetched,
            "prefetched_contract": prefetched_contract,
            "prefetched_degraded": prefetched_degraded,
            "transient_retries": len(retry_events),
        }
        # 只在确定性规则未命中时采纳 LLM 场景建议；显式/规则结果优先。
        if (
            settings.scenario_llm_resolve
            and str(state.get("scenario_source") or "") in {"", "fallback"}
            and decision.scenario
        ):
            candidate = get_profile(decision.scenario)
            if candidate is not None and candidate.id != "general":
                result["scenario"] = candidate.id
                result["scenario_source"] = "llm"
                result["scenario_signals"] = ["llm"]
                if settings.scenario_prompts_enabled:
                    result["scenario_prompt"] = scenario_prompt_for(candidate.id)
        return result

    return select_workflow
