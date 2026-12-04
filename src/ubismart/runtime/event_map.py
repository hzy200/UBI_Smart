"""LangGraph update → 领域事件的翻译层。

这里的所有方法都只做一件事：把节点返回的原始 update 变成前端可消费的
Event。它们不推进图、不执行工具、不写审计（审计仍在 core 里，由 mixin
调用）。拆出来的目的是让 `core.py` 只剩编排与生命周期。
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from ubismart.audit import AuditRecord
from ubismart.audit import models as audit_models
from ubismart.audit.logger import now_iso, sanitize_args, truncate
from ubismart.events import (
    ApprovalRequested,
    AssistantToken,
    BudgetWarning,
    ContextTrimmed,
    EstimationReady,
    Event,
    FileChanged,
    LoopDetected,
    OrchestrationFinished,
    PlanCreated,
    PlanRevised,
    ReasoningToken,
    RepairStarted,
    ReviewFinished,
    StageDone,
    SteeringApplied,
    StepFinished,
    StepStarted,
    SubAgentFinished,
    SubAgentStarted,
    TaskBlocked,
    TaskGraphCreated,
    TaskGraphExtended,
    ToolCallFinished,
    ToolCallStarted,
    Verification,
    WorkerFinished,
    WorkerStarted,
    WorkflowRevised,
    WorkflowSelected,
)
from ubismart.graph.nodes.approve import tool_level
from ubismart.platform.observability import inc, set_gauge
from ubismart.protocol.messages import reasoning_of, text_of
from ubismart.sandbox.policy import classify
from ubismart.sandbox.snapshots import ACTION_RESTORE
from ubismart.security.lab_network import lab_network_from_settings
from ubismart.tools.artifacts import (
    CallArtifact,
    FileArtifact,
    InterruptedArtifact,
    ShellArtifact,
    SubAgentArtifact,
    parse_artifact,
)
from ubismart.tools.delegate import DELEGATE_EXPLORE
from ubismart.tools.shell import SHELL_TOOL_NAME

if TYPE_CHECKING:
    from ubismart.runtime.stream import _StreamCtx

# 只有这些 action 才真正改动了文件；read 与空回滚等操作不发 FileChanged。
MUTATING_FILE_ACTIONS = frozenset(
    {
        "create",
        "overwrite",
        "edit",
        "move",
        "copy",
        "delete",
        "mkdir",
        ACTION_RESTORE,
    }
)

# 只有这两个节点的模型输出是给用户看的文本；planner 的结构化调用不流式渲染。
STREAMING_NODES = frozenset({"act", "respond"})

_PREVIEW_CHARS = 240
# SSE 单帧上限：事件只用于展示，不能把 file_write 的 content 或整段 diff
# 原样塞进流里（大文件会让单帧达到 MB 级，挤占带宽并拖慢前端解析）。
_MAX_ARG_CHARS = 2_000
_MAX_ARGS_CHARS = 16_000
_MAX_DIFF_CHARS = 64_000

# 无 artifact 的工具只能从文本粗判成败时，用这些前缀识别失败。
_FAILURE_MARKERS = ("工具执行异常：", "错误：")

# 摘要优先取这些关键参数（命令/路径/模式/查询），没有时退回前几个参数。
_SUMMARY_KEYS = ("command", "path", "pattern", "query")

_PLAN_DEGRADED_DETAIL = "规划未解析，已退化为单步执行"

_VERIFICATION_BLOCKING_STATUS = "failed"

def _verification_passed(raw: dict[str, Any]) -> bool:
    """**路由口径**的验证判定：只有 failed 需要拦截，其余都视为放行。"""
    return str(raw.get("status", "skipped")) != _VERIFICATION_BLOCKING_STATUS

def _verification_verdict(raw: dict[str, Any]) -> bool | None:
    """**审计**里的验证结论：True 通过 / False 失败 / **None 没验证**。

    与 `_verification_passed`（路由口径）刻意分开：路由只需要"要不要拦"，所以
    `not_configured` / `skipped` 都算"不拦"；但审计要回答的是"这次到底验证了没有"，
    把"没做"记成 `ok=True` 会让**验证有缺口在账上看不出来** —— 而审计本该是可信
    来源，这正是本项目最不能接受的失败模式之一（原 IMPROVEMENT_PLAN 的 P0-2，
    去向见 `docs/archive/README.md`）。
    """
    status = str(raw.get("status", "skipped"))
    if status == _VERIFICATION_BLOCKING_STATUS:
        return False
    if status == "ok":
        return True
    # error / not_configured / skipped：没验证成功，既不是通过也不是测试失败
    return None

_REVIEW_BLOCKING_STATUS = "blocked"

def _review_blocked(raw: dict[str, Any]) -> bool:
    """**路由口径**的审查判定：只有 blocked 改控制流，其余都只是记录。"""
    return str(raw.get("status", "skipped")) == _REVIEW_BLOCKING_STATUS

def _last_message(update: dict[str, Any]) -> Any:
    """取 update 消息列表的最后一条；为空返回 None。"""
    messages = update.get("messages") or []
    return messages[-1] if messages else None

def _worker_key(result: dict[str, Any]) -> str:
    """去重键：同一任务的重试是不同的 worker 运行。"""
    return (
        f"{result.get('worker_id', '')}:"
        f"{int(result.get('attempt', 1) or 1)}"
    )

def _preview(text: str, limit: int = _PREVIEW_CHARS) -> str:
    """截断到预览长度，超长以省略号收尾；用于事件里的短摘要。"""
    text = text.strip()
    return text if len(text) <= limit else f"{text[:limit]}…"


def _bounded_args(args: dict[str, Any]) -> dict[str, Any]:
    """把工具参数限长；大字段只保留前缀，完整内容仍在工作区。"""
    bounded: dict[str, Any] = {}
    total = 0
    for key, value in args.items():
        if isinstance(value, str) and len(value) > _MAX_ARG_CHARS:
            value = f"{value[:_MAX_ARG_CHARS]}…（已截断）"
        size = len(str(value))
        if total + size > _MAX_ARGS_CHARS:
            bounded[key] = "…（已截断）"
            continue
        bounded[key] = value
        total += size
    return bounded


def _bounded_diff(diff: str) -> str:
    """限制 diff 长度，避免大文件改动撑爆单帧事件。"""
    text = str(diff or "")
    if len(text) <= _MAX_DIFF_CHARS:
        return text
    return f"{text[:_MAX_DIFF_CHARS]}\n…（diff 已截断）"

def _summarize_args(args: dict[str, Any]) -> str:
    """从常见关键参数挑一个做一行摘要，供前端展示工具在做什么。"""
    for key in _SUMMARY_KEYS:
        if args.get(key):
            return str(args[key])
    return ", ".join(f"{k}={v}" for k, v in list(args.items())[:3])

def _add_usage(message: Any, input_tokens: int, output_tokens: int) -> tuple[int, int]:
    """把模型回报的用量累加进来（provider 没给就是 0）。

    用 provider 的 `usage_metadata` 而不是 tokenizer：无需额外依赖，
    口径也就是实际计费口径。
    """
    meta = getattr(message, "usage_metadata", None) or {}
    return (
        input_tokens + int(meta.get("input_tokens") or 0),
        output_tokens + int(meta.get("output_tokens") or 0),
    )


class EventMapMixin:
    """`AgentRuntime` 的事件翻译职责。"""

    # 节点名 → update 翻译处理器方法名；未登记的节点视为无需产出事件。
    _NODE_HANDLERS: dict[str, str] = {
        "planner": "_on_planner",
        "select_workflow": "_on_select_workflow",
        "plan_tasks": "_on_plan_tasks",
        "scheduler": "_on_scheduler",
        "synthesize": "_on_synthesize",
        "advance": "_on_advance",
        "replan": "_on_replan",
        "act": "_on_act",
        "tools": "_on_tools",
        "verify": "_on_verify",
        "review": "_on_review",
        "nudge": "_on_nudge",
        "repair": "_on_repair",
        "respond": "_on_respond",
    }

    def _open_step(
        self, ctx: _StreamCtx, index: int, total: int, text: str
    ) -> Iterator[Event]:
        """发 StepStarted。上一步若还开着，先补一个收口再开新的。"""
        if ctx.step_open:
            ctx.step_open = False
            yield StepFinished(index=ctx.step_idx, cancelled=True, text="")
        ctx.step_open = True
        ctx.progress["step_open"] = True
        yield StepStarted(index=index, total=total, text=text)

    def _close_step(
        self, ctx: _StreamCtx, *, cancelled: bool = False
    ) -> Iterator[Event]:
        """收口当前步骤。已经关了就是空操作，不会多发一个事件。"""
        if not ctx.step_open:
            return
        ctx.step_open = False
        ctx.progress["step_open"] = False
        yield StepFinished(index=ctx.step_idx, cancelled=cancelled, text="")

    def _update_events(
        self, ctx: _StreamCtx, node: str, update: dict[str, Any]
    ) -> Iterator[Event]:
        """把单个节点的 update 翻成事件；未知节点原样忽略。"""
        retries = int(update.get("transient_retries") or 0)
        if retries:
            ctx.progress["transient_retries"] = (
                int(ctx.progress.get("transient_retries", 0)) + retries
            )

        # grounding 只进 per-run progress 供收尾计数，不产事件、不改答复。
        grounding = update.get("grounding_evidence")
        if isinstance(grounding, dict):
            ctx.progress["grounding_evidence"] = {
                "total": max(0, int(grounding.get("total", 0) or 0)),
                "unverified": max(
                    0, int(grounding.get("unverified", 0) or 0)
                ),
            }

        trim = update.get("context_trim")
        if isinstance(trim, dict):
            reported = getattr(
                _last_message(update), "usage_metadata", None
            ) or {}
            yield ContextTrimmed(
                node=str(trim.get("node") or node),
                trimmed=int(trim.get("trimmed", 0) or 0),
                before_chars=int(trim.get("before_chars", 0) or 0),
                after_chars=int(trim.get("after_chars", 0) or 0),
                before_tokens=int(trim.get("before_tokens", 0) or 0),
                after_tokens=int(trim.get("after_tokens", 0) or 0),
                escalated=bool(trim.get("escalated")),
                budget_chars=int(trim.get("budget_chars", 0) or 0),
                budget_tokens=int(trim.get("budget_tokens", 0) or 0),
                reported_tokens=int(reported.get("input_tokens") or 0),
            )

        # Phase 3D：四个 steering 消费点共用同一套事件载荷。
        if node.startswith("steering"):
            yield from self._on_steering(ctx, update)
            return

        handler = self._NODE_HANDLERS.get(node)
        if handler is not None:
            events = getattr(self, handler)(ctx, update)
            if events is not None:
                yield from events

    def _on_steering(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """steering 消费节点的统一翻译：应用结果、/add 改写计划、取消收口。"""
        version = update.get("plan_version")
        if version is not None:
            ctx.progress["plan_version"] = int(version or 0)
        if update.get("steering_aborted"):
            ctx.progress["steering_aborted"] = True
        rollback_steps = update.get("steering_rollback_steps")
        if rollback_steps:
            ctx.progress["rollback_steps"] = int(rollback_steps or 0)
        for applied in update.get("steering_applied") or []:
            yield SteeringApplied(
                action=str(applied.get("action", "")),
                task_id=str(applied.get("task_id", "")),
                detail=str(applied.get("detail", "")),
            )
        if "plan" in update:
            # direct 模式 /add 会直接改写计划。事件层必须同步，否则下一次
            # StepStarted 用的是旧 plan，文案为空、total 也不对。
            steps = [step for step in (update.get("plan") or []) if step]
            kinds = [str(kind) for kind in (update.get("plan_kinds") or [])]
            ctx.plan = steps
            ctx.progress["plan"] = steps
            if kinds:
                ctx.plan_kinds = kinds
                ctx.progress["plan_kinds"] = kinds
            yield PlanRevised(
                steps=steps,
                kinds=kinds or ctx.plan_kinds,
                step_idx=ctx.step_idx,
                plan_version=int(ctx.progress.get("plan_version", 0) or 0),
            )
        if update.get("steering_cancelled"):
            yield from self._close_step(ctx, cancelled=True)

    def _on_planner(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """规划完成：记录计划并落审计，发 PlanCreated 并打开第 0 步。"""
        ctx.plan = [s for s in (update.get("plan") or []) if s]
        ctx.plan_kinds = [str(k) for k in (update.get("plan_kinds") or [])]
        ctx.step_idx = 0
        ctx.progress["plan"] = ctx.plan
        ctx.progress["plan_kinds"] = ctx.plan_kinds
        ctx.progress["step_idx"] = 0
        ctx.progress["plan_version"] = int(update.get("plan_version") or 0)
        if ctx.plan:
            # 降级必须同时进事件与审计：只在事件里说的话，
            # 事后复盘仍然查不到「这次规划其实是失败的」。
            degraded = bool(update.get("plan_degraded"))
            self._audit(
                AuditRecord(
                    ts=now_iso(),
                    kind=audit_models.PLAN,
                    thread_id=ctx.thread_id,
                    steps=ctx.plan,
                    kinds=ctx.plan_kinds or None,
                    detail=_PLAN_DEGRADED_DETAIL if degraded else "",
                )
            )
            yield PlanCreated(
                steps=ctx.plan,
                kinds=ctx.plan_kinds,
                degraded=degraded,
                plan_version=int(update.get("plan_version") or 0),
            )
        yield from self._open_step(
            ctx, 0, max(len(ctx.plan), 1), ctx.plan[0] if ctx.plan else ""
        )

    def _on_select_workflow(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """编排工作流选择结果 → WorkflowSelected + 审计；无选择时静默。"""
        if "workflow" not in update:
            return
        workflow = str(update.get("workflow", ""))
        reason = str(update.get("workflow_reason", ""))
        ctx.progress["workflow"] = workflow
        self._audit(
            AuditRecord(
                ts=now_iso(),
                kind=audit_models.WORKFLOW,
                thread_id=ctx.thread_id,
                workflow=workflow,
                detail=truncate(reason),
            )
        )
        yield WorkflowSelected(workflow=workflow, reason=reason)

    def _on_plan_tasks(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """任务图生成：发 TaskGraphCreated，可选预估卡与工作流修订事件。"""
        tasks = update.get("tasks") or []
        if "tasks" not in update:
            return
        degraded = bool(update.get("orchestrator_degraded"))
        degradation_note = str(update.get("orchestrator_summary", "")).strip()
        self._audit(
            AuditRecord(
                ts=now_iso(),
                kind=audit_models.TASK_GRAPH,
                thread_id=ctx.thread_id,
                workflow=ctx.progress.get("workflow"),
                steps=[str(task.get("goal", "")) for task in tasks],
                detail=(
                    "任务图已降级"
                    + (f"：{degradation_note}" if degradation_note else "")
                    if degraded
                    else ""
                ),
            )
        )
        yield TaskGraphCreated(
            tasks=tasks,
            degraded=degraded,
            plan_version=int(update.get("plan_version") or 0),
        )
        estimation = update.get("estimation_card") or {}
        if estimation:
            ctx.progress["estimation_card"] = dict(estimation)
            yield EstimationReady(
                card=dict(estimation),
                plan_version=int(update.get("plan_version") or 0),
            )
        revised_reason = str(update.get("workflow_revised_reason") or "")
        if revised_reason:
            yield WorkflowRevised(
                reason=revised_reason,
                tasks=tasks,
                plan_version=int(update.get("plan_version") or 0),
            )

    def _on_scheduler(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """scheduler 的 updates 分支：补齐 custom 流未覆盖的 worker/阻塞/扩展事件。"""
        results = update.get("worker_results") or []
        emitted = int(ctx.progress.get("workers_emitted", 0))
        fresh = results[emitted:]
        # custom 流已经实时发过的事件不再重复；直接调用节点
        # （单测）没有 custom writer 时，这里负责补齐。
        started_seen = ctx.progress.setdefault("worker_started_keys", set())
        finished_seen = ctx.progress.setdefault("worker_finished_keys", set())
        for result in fresh:
            key = _worker_key(result)
            if key in started_seen:
                continue
            started_seen.add(key)
            yield WorkerStarted(
                worker_id=str(result.get("worker_id", "")),
                task_id=str(result.get("task_id", "")),
                role=str(result.get("role", "")),
                goal=str(result.get("goal", "")),
                attempt=int(result.get("attempt", 1)),
                queue_wait_ms=int(result.get("queue_wait_ms", 0)),
            )
        for result in fresh:
            key = _worker_key(result)
            if key in finished_seen:
                continue
            finished_seen.add(key)
            yield from self._worker_events(result, ctx.thread_id, ctx.progress)
        ctx.progress["workers_emitted"] = len(results)
        # custom 流没覆盖到的阻塞（例如直接调用节点、或收尾时批量置位）
        # 在 updates 分支补齐；按 task_id 去重，避免边界重入重复发。
        status = update.get("task_status") or {}
        tasks_by_id = {
            str(task.get("id", "")): task
            for task in (update.get("tasks") or [])
            if isinstance(task, dict)
        }
        blocked_seen = ctx.progress.setdefault("task_blocked_keys", set())
        if isinstance(status, dict):
            for task_id, value in status.items():
                if value != "blocked" or task_id in blocked_seen:
                    continue
                blocked_seen.add(task_id)
                task = tasks_by_id.get(task_id) or {}
                yield TaskBlocked(
                    task_id=str(task_id),
                    role=str(task.get("role", "")),
                    reason=str(
                        task.get("blocked_reason")
                        or "依赖未满足或调度限制"
                    ),
                )
        # 事件驱动 scheduler 在同一个节点里完成动态扩展，
        # 没有独立的 extend_tasks 更新可翻译。
        added = update.get("task_extensions_applied") or []
        rejected = update.get("task_extension_errors") or []
        if added or rejected:
            if added:
                self._audit(
                    AuditRecord(
                        ts=now_iso(),
                        kind=audit_models.TASK_GRAPH,
                        thread_id=ctx.thread_id,
                        workflow=ctx.progress.get("workflow"),
                        steps=[str(task.get("goal", "")) for task in added],
                        detail=(
                            f"运行中扩展 {len(added)} 个只读任务"
                            + (f"；拒绝 {len(rejected)} 个" if rejected else "")
                        ),
                    )
                )
            yield TaskGraphExtended(added=added, rejected=rejected)
        if update.get("scheduler_done"):
            ctx.progress["orchestration_metrics"] = (
                self._compute_orchestration_metrics(ctx, update)
            )

    def _compute_orchestration_metrics(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> dict[str, Any]:
        """无效步占比 / 每成功任务 token / 熔断位置 / 估算偏差。

        这些指标只在这里算一次；审计在 synthesize 记录里落盘，避免同一轮
        产生两条 ORCHESTRATION 记录。
        """
        results = update.get("worker_results") or []
        estimation = ctx.progress.get("estimation_card") or {}
        total = len(results)
        success = sum(
            1 for item in results if item.get("status") == "success"
        )
        invalid = sum(
            1
            for item in results
            if item.get("status") in {"failed", "blocked", "cancelled"}
        )
        actual_tokens = sum(
            int(item.get("input_tokens") or 0)
            + int(item.get("output_tokens") or 0)
            for item in results
        )
        actual_wall_ms = sum(
            int(item.get("duration_ms") or 0) for item in results
        )
        actual_tool_calls = sum(
            len(item.get("tool_calls") or []) for item in results
        )
        verify_failures = sum(
            1
            for item in results
            if str((item.get("verification") or {}).get("status"))
            in {"failed", "error"}
        )
        invalid_ratio = (invalid / total) if total else 0.0
        tokens_per_success = (
            actual_tokens / success if success else 0.0
        )
        p50_tokens = int(estimation.get("p50_tokens") or 0)
        deviation = (
            (actual_tokens - p50_tokens) / p50_tokens
            if p50_tokens > 0
            else 0.0
        )
        set_gauge("agent_invalid_step_ratio", invalid_ratio)
        set_gauge("agent_tokens_per_success", tokens_per_success)
        set_gauge("agent_estimation_deviation_ratio", deviation)

        budget_abort = update.get("budget_abort") or {}
        loop_abort = update.get("loop_abort") or {}
        aborted = bool(
            budget_abort
            or loop_abort
            or update.get("token_budget_exhausted")
            or float(
                (update.get("budget_snapshot") or {})
                .get("ratios", {})
                .get("steps", 0)
                or 0
            )
            >= 1.0
        )
        phase = ""
        if aborted:
            verifying = any(
                str((item.get("verification") or {}).get("status"))
                in {"failed", "error"}
                for item in results
            )
            if not results:
                phase = "before_execution"
            elif verifying:
                phase = "verification"
            else:
                phase = "execution"
            inc("agent_aborts_total", {"phase": phase})
        checkpoints = [
            item
            for item in (update.get("control_checkpoints") or [])
            if isinstance(item, dict)
        ]
        gate = estimation.get("gate") or {}
        return {
            "est_steps": int(estimation.get("est_steps") or 0) or None,
            "est_tool_calls": int(
                estimation.get("est_tool_calls") or 0
            )
            or None,
            "est_tokens_p50": p50_tokens or None,
            "est_tokens_p90": int(estimation.get("p90_tokens") or 0)
            or None,
            "est_wall_ms_p50": int(estimation.get("p50_wall_ms") or 0)
            or None,
            "est_wall_ms_p90": int(estimation.get("p90_wall_ms") or 0)
            or None,
            "actual_steps": total,
            "actual_tool_calls": actual_tool_calls,
            "actual_tokens": actual_tokens,
            "actual_wall_ms": actual_wall_ms,
            "invalid_steps": invalid,
            "invalid_step_ratio": invalid_ratio,
            "state_from": "RUNNING",
            "state_to": "ABORTED" if aborted else "DONE",
            "checkpoint_id": (
                str(checkpoints[-1].get("checkpoint_id", ""))
                if checkpoints
                else None
            ),
            "rollback_level": (
                "L2"
                if any(
                    item.get("status") == "failed" for item in checkpoints
                )
                else None
            ),
            "concurrency_unit": "coroutine",
            "isolation_level": str(
                gate.get("isolation_level", "")
            )
            or None,
            "approval_ack_ms": ctx.progress.get("approval_ack_ms"),
            "abort_phase": phase,
            "deviation": deviation,
            "tokens_per_success": tokens_per_success,
            "verify_failures": verify_failures,
            "task_status": dict(update.get("task_status") or {}),
            "budget_abort": dict(budget_abort),
            "loop_abort": dict(loop_abort),
        }

    def _on_synthesize(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """fan-in 收尾：把聚合指标写成一条 ORCHESTRATION 审计并结束编排。"""
        completed = int(update.get("orchestrator_completed", 0))
        failed = int(update.get("orchestrator_failed", 0))
        summary = str(update.get("orchestrator_summary", ""))
        metrics = ctx.progress.get("orchestration_metrics") or {}
        self._audit(
            AuditRecord(
                ts=now_iso(),
                kind=audit_models.ORCHESTRATION,
                thread_id=ctx.thread_id,
                workflow=ctx.progress.get("workflow"),
                ok=failed == 0,
                detail=truncate(summary),
                est_steps=metrics.get("est_steps"),
                est_tool_calls=metrics.get("est_tool_calls"),
                est_tokens_p50=metrics.get("est_tokens_p50"),
                est_tokens_p90=metrics.get("est_tokens_p90"),
                est_wall_ms_p50=metrics.get("est_wall_ms_p50"),
                est_wall_ms_p90=metrics.get("est_wall_ms_p90"),
                actual_steps=metrics.get("actual_steps"),
                actual_tool_calls=metrics.get("actual_tool_calls"),
                actual_tokens=metrics.get("actual_tokens"),
                actual_wall_ms=metrics.get("actual_wall_ms"),
                invalid_steps=metrics.get("invalid_steps"),
                invalid_step_ratio=metrics.get("invalid_step_ratio"),
                state_from=metrics.get("state_from"),
                state_to=metrics.get("state_to"),
                checkpoint_id=metrics.get("checkpoint_id"),
                rollback_level=metrics.get("rollback_level"),
                concurrency_unit=metrics.get("concurrency_unit"),
                isolation_level=metrics.get("isolation_level"),
                approval_ack_ms=metrics.get("approval_ack_ms"),
            )
        )
        yield OrchestrationFinished(
            completed=completed, failed=failed, summary=summary
        )

    def _on_advance(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """步进到下一步：先收口旧步（带旧 index），再开新步。"""
        # 先收口再推进：补发的 StepFinished 必须带**旧**的 index，
        # 而 step_idx 下一行就要被改掉
        yield from self._close_step(ctx)
        ctx.step_idx = int(update.get("step_idx", ctx.step_idx + 1))
        ctx.progress["step_idx"] = ctx.step_idx
        yield from self._open_step(
            ctx,
            ctx.step_idx,
            len(ctx.plan),
            ctx.plan[ctx.step_idx] if ctx.step_idx < len(ctx.plan) else "",
        )

    def _on_replan(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """执行中重规划：只改写剩余步骤，必要时收口被砍掉的当前步。"""
        # 节点不修订时返回空更新，只有真改了才发事件
        if "plan" not in update:
            return
        revised = [s for s in (update.get("plan") or []) if s]
        plan_kinds = [str(k) for k in (update.get("plan_kinds") or [])]
        detail = (
            f"剩余 {max(len(ctx.plan) - ctx.step_idx, 0)} 步"
            f" → {max(len(revised) - ctx.step_idx, 0)} 步"
        )
        ctx.plan = revised
        ctx.progress["plan"] = ctx.plan
        ctx.progress["plan_kinds"] = plan_kinds
        ctx.progress["plan_version"] = int(update.get("plan_version") or 0)
        self._audit(
            AuditRecord(
                ts=now_iso(),
                kind=audit_models.REPLAN,
                thread_id=ctx.thread_id,
                steps=ctx.plan,
                kinds=plan_kinds or None,
                detail=detail,
            )
        )
        yield PlanRevised(
            steps=ctx.plan,
            kinds=plan_kinds,
            step_idx=ctx.step_idx,
            plan_version=int(update.get("plan_version") or 0),
        )
        # 计划被砍到当前这步之前（含当前这步）时，路由会直接去收尾，
        # act 再也不跑 —— 这一步必须在这里收口，否则前端的进度条
        # 永远停在「进行中」
        if ctx.step_idx >= len(ctx.plan):
            yield from self._close_step(ctx, cancelled=True)

    def _on_act(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """act 节点：累加 token、为每个 tool_call 发 ToolCallStarted，无调用则收步。"""
        last = _last_message(update)
        ctx.input_tokens, ctx.output_tokens = _add_usage(
            last, ctx.input_tokens, ctx.output_tokens
        )
        ctx.progress["input_tokens"] = ctx.input_tokens
        ctx.progress["output_tokens"] = ctx.output_tokens
        calls = getattr(last, "tool_calls", None) or []
        for call in calls:
            started = self._tool_started(
                str(call.get("name", "")),
                dict(call.get("args") or {}),
                str(call.get("id", "")),
            )
            ctx.pending[started.call_id] = started
            yield started
            # 与 ToolCallStarted 并列：delegate 本身也是一次工具调用，
            # 但前端需要知道「这是一次委派、目标是什么」。
            if started.name == DELEGATE_EXPLORE:
                yield SubAgentStarted(
                    agent_id=started.call_id,
                    parent_call_id=started.call_id,
                    role="explore",
                    goal=str(dict(call.get("args") or {}).get("goal", "")),
                )
        if not calls:
            ctx.step_open = False
            ctx.progress["step_open"] = False
            yield StepFinished(
                index=ctx.step_idx,
                budget_exhausted=bool(update.get("budget_exhausted")),
                text=text_of(last),
            )

    def _on_tools(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """tools 节点：把每条 ToolMessage 翻成收口事件、子智能体与文件改动事件。"""
        for message in update.get("messages") or []:
            finished = self._tool_finished(message)
            started = ctx.pending.pop(finished.call_id, None)
            self._audit_tool_call(started, finished, ctx.thread_id)
            yield finished

            if started is not None and started.name == DELEGATE_EXPLORE:
                artifact = parse_artifact(getattr(message, "artifact", None))
                if isinstance(artifact, SubAgentArtifact):
                    # 子智能体的 token 也算进本轮总量：不记的话，
                    # 开启委派后成本会系统性偏低。
                    ctx.input_tokens += artifact.input_tokens
                    ctx.output_tokens += artifact.output_tokens
                    ctx.progress["input_tokens"] = ctx.input_tokens
                    ctx.progress["output_tokens"] = ctx.output_tokens
                    self._audit_subagent(artifact, ctx.thread_id)
                    yield self._subagent_finished(artifact)
                else:
                    # 被拒 / 预算耗尽 / 子智能体异常：没有结构化产物，
                    # 但 started 已经发过，必须配对收口。
                    # `rejected` 与 `failed` 必须分开：前者是宿主
                    # 没让它跑（预算/审批），后者是跑了但没成。
                    yield SubAgentFinished(
                        agent_id=started.call_id,
                        status=(
                            "rejected" if finished.rejected else "failed"
                        ),
                        summary=_preview(
                            str(getattr(message, "content", ""))
                        ),
                    )

            for changed in self._file_changes(message):
                self._audit_file_change(changed, ctx.thread_id)
                yield changed

    def _on_verify(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """验证结果：作废上轮审查、记录结果并发 Verification；审计用三态 ok。"""
        raw = update.get("verification") or {}
        # 新的验证结果让上一次的审查结论作废：审查总是紧跟在验证
        # 之后，所以"当前卡在哪一关"只需要看最新的一对。
        ctx.last_review = {}
        ctx.progress["last_review"] = {}
        if raw:
            ctx.last_verification = raw
            ctx.progress["last_verification"] = raw
            event = self._verification(raw)
            self._audit(
                AuditRecord(
                    ts=now_iso(),
                    kind=audit_models.VERIFY,
                    thread_id=ctx.thread_id,
                    # 没做验证时记 None（未验证），不记 True（通过）
                    ok=_verification_verdict(raw),
                    detail=truncate(
                        f"[{raw.get('kind', 'none')}] "
                        f"{raw.get('command', '')} → {raw.get('summary', '')}"
                    ),
                )
            )
            yield event

    def _on_review(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """审查结果：记录状态、落审计并发 ReviewFinished。"""
        raw = update.get("review") or {}
        if raw:
            ctx.last_review = raw
            ctx.progress["last_review"] = raw
            blocked = _review_blocked(raw)
            self._audit(
                AuditRecord(
                    ts=now_iso(),
                    kind=audit_models.REVIEW,
                    thread_id=ctx.thread_id,
                    ok=not blocked,
                    detail=truncate(
                        f"{raw.get('checked_files', 0)} 个改动文件 → "
                        f"{raw.get('summary', '')}"
                    ),
                )
            )
            yield self._review(raw)

    def _on_nudge(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> None:
        """空步骤打回重做的留痕：只写审计、不发事件（前端仍在同一步）。"""
        # 一步没产生任何改动被打回重做。**刻意不发事件**：
        # 它不是给用户看的结果，而是"这一步还没做完"的内部重试 ——
        # 前端时间线上会看到这一步继续在动。但审计必须留痕：
        # 事后要能回答"这次运行里有几步是被打回来的"。
        self._audit(
            AuditRecord(
                ts=now_iso(),
                kind=audit_models.NUDGE,
                thread_id=ctx.thread_id,
                detail=truncate(
                    f"第 {ctx.step_idx + 1} 步未产生改动，已要求重做"
                ),
            )
        )

    def _on_repair(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> Iterator[Event]:
        """修复轮开始：按阻断来源（审查/验证）取摘要并发 RepairStarted。"""
        attempt = int(update.get("retry", 0))
        limit = self.settings.max_repair_rounds
        # 摘要按**阻断来源**取：修的是谁就说什么。一味看
        # last_verification，在"审查阻断"时会带出验证的 ok 摘要。
        if _review_blocked(ctx.last_review):
            summary = str(ctx.last_review.get("summary", ""))
            issues = self._review(ctx.last_review).findings
        else:
            summary = str(ctx.last_verification.get("summary", ""))
            issues = self._verification(ctx.last_verification).issues
        self._audit(
            AuditRecord(
                ts=now_iso(),
                kind=audit_models.REPAIR,
                thread_id=ctx.thread_id,
                detail=truncate(f"第 {attempt}/{limit} 次修复（{summary}）"),
            )
        )
        yield RepairStarted(
            attempt=attempt,
            limit=limit,
            summary=summary,
            issues=issues,
        )

    def _on_respond(
        self, ctx: _StreamCtx, update: dict[str, Any]
    ) -> None:
        """收尾答复：累加 token 并记录最终答复文本（事件由 stream 收尾发出）。"""
        last = _last_message(update)
        ctx.input_tokens, ctx.output_tokens = _add_usage(
            last, ctx.input_tokens, ctx.output_tokens
        )
        ctx.progress["input_tokens"] = ctx.input_tokens
        ctx.progress["output_tokens"] = ctx.output_tokens
        ctx.answer = text_of(last)

    def _custom_events(
        self, ctx: _StreamCtx, data: Any
    ) -> Iterator[Event]:
        """翻译 scheduler 经 `get_stream_writer` 推送的 custom 事件。

        与 updates 分支共用同一组去重键，确保实时进度与离线补齐不会重复
        下发同一条 worker/阻塞/扩展事件。
        """
        # Phase 4：dispatch 通过 get_stream_writer 实时推送 worker
        # 开始/结束；updates 分支只补齐没被流式发过的事件。
        payload_data = data if isinstance(data, dict) else {}
        kind = str(payload_data.get("type", ""))
        if kind == "worker_started":
            key = _worker_key(payload_data)
            seen = ctx.progress.setdefault("worker_started_keys", set())
            if key not in seen:
                seen.add(key)
                yield WorkerStarted(
                    worker_id=str(payload_data.get("worker_id", "")),
                    task_id=str(payload_data.get("task_id", "")),
                    role=str(payload_data.get("role", "")),
                    goal=str(payload_data.get("goal", "")),
                    attempt=int(payload_data.get("attempt", 1)),
                    queue_wait_ms=int(payload_data.get("queue_wait_ms") or 0),
                )
        elif kind == "worker_finished":
            result = payload_data.get("result") or {}
            key = _worker_key(result)
            seen = ctx.progress.setdefault("worker_finished_keys", set())
            if key not in seen:
                seen.add(key)
                yield from self._worker_events(
                    result, ctx.thread_id, ctx.progress
                )
        elif kind == "task_blocked":
            task_id = str(payload_data.get("task_id", ""))
            seen = ctx.progress.setdefault("task_blocked_keys", set())
            if task_id and task_id not in seen:
                seen.add(task_id)
                yield TaskBlocked(
                    task_id=task_id,
                    role=str(payload_data.get("role", "")),
                    reason=str(payload_data.get("reason", "")),
                )
        elif kind == "loop_detected":
            yield LoopDetected(
                task_id=str(payload_data.get("task_id", "")),
                tool=str(payload_data.get("tool", "")),
                count=int(payload_data.get("count") or 0),
                reason=str(payload_data.get("reason", "")),
            )
        elif kind == "stage_done":
            yield StageDone(
                stage=int(payload_data.get("stage") or 0),
                status=str(payload_data.get("status", "")),
                reason=str(payload_data.get("reason", "")),
                completed=int(payload_data.get("completed") or 0),
                failed=int(payload_data.get("failed") or 0),
                checkpoint_id=str(payload_data.get("checkpoint_id", "")),
                plan_version=int(payload_data.get("plan_version") or 0),
            )
        elif kind == "budget_warning":
            level = str(payload_data.get("level", "warning"))
            dimension = str(payload_data.get("dimension", ""))
            key = f"{level}:{dimension}"
            seen = ctx.progress.setdefault("budget_warning_keys", set())
            if key and key not in seen:
                seen.add(key)
                yield BudgetWarning(
                    level="exhausted" if level == "exhausted" else "warning",
                    dimension=dimension,
                    used=int(payload_data.get("used") or 0),
                    limit=int(payload_data.get("limit") or 0),
                    ratio=float(payload_data.get("ratio") or 0.0),
                    message=str(payload_data.get("message", "")),
                )

    def _message_events(
        self, ctx: _StreamCtx, data: Any
    ) -> Iterator[Event]:
        """翻译 `messages` 流：只渲染 act/respond 的 token（含推理过程）。"""
        chunk, meta = data
        node = meta.get("langgraph_node", "")
        if node not in STREAMING_NODES:
            return
        reasoning = reasoning_of(chunk)
        if reasoning:
            yield ReasoningToken(node=node, text=reasoning)
        text = text_of(chunk)
        if not text:
            return
        if node == "respond":
            ctx.streamed.append(text)
        yield AssistantToken(node=node, text=text)

    def _interrupt_events(
        self, ctx: _StreamCtx, suspension: Any, seen: set[str]
    ) -> Iterator[Event]:
        """翻译 `__interrupt__`：steering pause 发 SteeringApplied，其余按审批处理。

        `seen` 按 interrupt id 去重，避免恢复后重放时重复提示。
        """
        for item in suspension:
            key = str(getattr(item, "id", "") or "")
            if key:
                if key in seen:
                    continue
                seen.add(key)
            payload = getattr(item, "value", None) or {}
            if payload.get("steering") == "pause":
                yield SteeringApplied(
                    action="pause",
                    detail=str(payload.get("message", "")),
                )
            else:
                ctx.progress["approval_requested_at"] = time.time()
                yield from self._interrupt_requests([item])

    def _interrupt_requests(self, suspension: Any) -> list[ApprovalRequested]:
        """把 approval_gate 挂起时抛出的 payload 翻译成审批事件。"""
        requests: list[ApprovalRequested] = []
        for item in suspension or ():
            payload = getattr(item, "value", None) or {}
            for raw in payload.get("requests", []) or []:
                requests.append(
                    ApprovalRequested(
                        request_id=str(raw.get("call_id", "")),
                        tool=str(raw.get("tool", "")),
                        command=str(raw.get("command", "")),
                        level=str(raw.get("level", "")),
                        level_int=int(raw.get("level_int", 0) or 0),
                        reason=str(raw.get("reason", "")),
                        plan_version=int(raw.get("plan_version", 0) or 0),
                        ack_timeout_ms=int(
                            getattr(
                                self.settings,
                                "approval_ack_timeout_s",
                                300,
                            )
                            or 0
                        )
                        * 1000,
                        default_action=str(
                            getattr(
                                self.settings,
                                "approval_default_action",
                                "pause",
                            )
                            or ""
                        ),
                    )
                )
        return requests

    def _worker_events(
        self,
        result: dict[str, Any],
        thread_id: str,
        progress: dict[str, Any],
    ) -> Iterator[Event]:
        """一个 worker 结果 → WorkerFinished + 审计（custom/updates 共用）。

        只在结果首次被消费时调用；调用方用 `_worker_key` 去重。
        """
        status = str(result.get("status", ""))
        input_tokens = int(result.get("input_tokens") or 0)
        output_tokens = int(result.get("output_tokens") or 0)
        if input_tokens or output_tokens:
            progress["worker_input_tokens"] = (
                int(progress.get("worker_input_tokens", 0)) + input_tokens
            )
            progress["worker_output_tokens"] = (
                int(progress.get("worker_output_tokens", 0)) + output_tokens
            )
            progress["worker_tokens_reported"] = True

        yield WorkerFinished(
            worker_id=str(result.get("worker_id", "")),
            task_id=str(result.get("task_id", "")),
            role=str(result.get("role", "")),
            status=status,
            summary=str(result.get("summary", "")),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            duration_ms=int(result.get("duration_ms") or 0),
            attempt=int(result.get("attempt", 1)),
            merged=bool(result.get("merged")),
            merge_error=str(result.get("merge_error", "")),
            tool_calls=len(result.get("tool_calls") or []),
            queue_wait_ms=int(result.get("queue_wait_ms") or 0),
            llm_ms=int(result.get("llm_ms") or 0),
            tool_ms=int(result.get("tool_ms") or 0),
            timed_out=bool(result.get("timed_out")),
            artifact_id=str(result.get("artifact_id", "")),
            depth=int(result.get("depth") or 0),
            priority=int(result.get("priority") or 0),
            scope_violations=[
                str(item) for item in (result.get("scope_violations") or [])
            ],
        )
        self._audit(
            AuditRecord(
                ts=now_iso(),
                kind=audit_models.WORKER,
                thread_id=thread_id,
                task_id=str(result.get("task_id", "")),
                role=str(result.get("role", "")),
                worker_id=str(result.get("worker_id", "")),
                attempt=int(result.get("attempt", 1)),
                merged=bool(result.get("merged")),
                artifact_id=str(result.get("artifact_id") or "") or None,
                timed_out=bool(result.get("timed_out")),
                queue_wait_ms=int(result.get("queue_wait_ms") or 0) or None,
                llm_ms=int(result.get("llm_ms") or 0) or None,
                tool_ms=int(result.get("tool_ms") or 0) or None,
                depth=int(result.get("depth") or 0) or None,
                priority=int(result.get("priority") or 0) or None,
                parent_sub_id=(
                    str(result.get("parent_sub_id") or "") or None
                ),
                fanout_index=(
                    int(result.get("fanout_index") or 0)
                    if result.get("sub_spawn_mode")
                    else None
                ),
                sub_spawn_mode=(
                    str(result.get("sub_spawn_mode") or "") or None
                ),
                sub_budget_used=(
                    int(result.get("sub_budget_used") or 0) or None
                ),
                scope_violations=[
                    str(item)
                    for item in (result.get("scope_violations") or [])
                ],
                ok=(
                    True
                    if status == "success"
                    else False
                    if status == "failed"
                    else None
                ),
                detail=truncate(
                    str(result.get("summary", ""))
                    + (
                        f" | error={result.get('error')}"
                        if result.get("error")
                        else ""
                    )
                    + (
                        f" | merge_error={result.get('merge_error')}"
                        if result.get("merge_error")
                        else ""
                    )
                    + (
                        " | snapshots="
                        + ",".join(
                            str(item)
                            for item in (result.get("snapshot_ids") or [])
                        )
                        if result.get("snapshot_ids")
                        else ""
                    )
                ),
                input_tokens=input_tokens or None,
                output_tokens=output_tokens or None,
                duration_ms=int(result.get("duration_ms") or 0),
            )
        )
        # worker 内部的工具调用逐条落账；否则子智能体改了哪些文件只存在于
        # 摘要里，审计无法追溯。
        for call in result.get("tool_calls") or []:
            call_name = str(call.get("name", ""))
            call_args = dict(call.get("args") or {})
            level = tool_level(call_name, call_args)
            self._audit(
                AuditRecord(
                    ts=now_iso(),
                    kind=audit_models.TOOL_CALL,
                    thread_id=thread_id,
                    call_id=str(call.get("call_id", "")),
                    tool=call_name,
                    args=sanitize_args(call_args),
                    level=level.label,
                    decision=audit_models.DECISION_AUTO,
                    ok=bool(call.get("ok")),
                    duration_ms=call.get("duration_ms"),
                    agent_id=str(result.get("worker_id", "")) or None,
                    task_id=str(result.get("task_id", "")) or None,
                )
            )

    def _tool_started(self, name: str, args: dict[str, Any], call_id: str = "") -> ToolCallStarted:
        """发工具调用开始事件；shell 会重判等级，仅用于前端着色。"""
        # 这里重新判一次等级纯粹是为了给前端着色；真正的放行/拒绝在工具内部，
        # 不存在"UI 判定通过就执行"的路径。
        level = None
        if name == SHELL_TOOL_NAME:
            level = classify(
                str(args.get("command", "")),
                read_deny_globs=self.settings.read_deny_globs,
                lab_network=lab_network_from_settings(self.settings),
            ).level.label
        return ToolCallStarted(
            call_id=call_id,
            name=name,
            args=_bounded_args(args),
            summary=_summarize_args(args),
            level=level,
        )

    def _tool_finished(self, message: Any) -> ToolCallFinished:
        """按 artifact 类型翻译工具结果，尽量给出结构化成败、决策与等级。"""
        name = str(getattr(message, "name", "") or "")
        call_id = str(getattr(message, "tool_call_id", "") or "")
        content = str(getattr(message, "content", ""))
        preview = _preview(content)
        artifact = parse_artifact(getattr(message, "artifact", None))

        if isinstance(artifact, ShellArtifact):
            return ToolCallFinished(
                call_id=call_id,
                name=name,
                ok=artifact.ok,
                rejected=artifact.rejected,
                decision=artifact.decision,
                exit_code=artifact.exit_code,
                duration_ms=artifact.duration_ms,
                level=artifact.level_label or None,
                preview=preview,
            )

        if isinstance(artifact, FileArtifact):
            return ToolCallFinished(
                call_id=call_id,
                name=name,
                ok=artifact.ok,
                rejected=artifact.rejected,
                decision=artifact.decision,
                duration_ms=artifact.duration_ms,
                level="文件工具",
                preview=preview,
            )

        if isinstance(artifact, InterruptedArtifact):
            # 副作用执行到一半中断：既不能记成功，也不能断言失败。
            return ToolCallFinished(
                call_id=call_id,
                name=name,
                ok=False,
                interrupted=True,
                decision=artifact.decision,
                duration_ms=artifact.duration_ms,
                preview=preview,
            )

        if isinstance(artifact, CallArtifact):
            # 非 shell / 非文件的工具（git_commit、deps_install、run_tests…）。
            # 被拒时也走这里，level 用工具自身的等级，而不是「文件工具」。
            return ToolCallFinished(
                call_id=call_id,
                name=name,
                ok=artifact.ok,
                rejected=artifact.rejected,
                skipped=artifact.skipped,
                decision=artifact.decision,
                duration_ms=artifact.duration_ms,
                level=artifact.level_label or None,
                preview=preview,
            )

        if isinstance(artifact, SubAgentArtifact):
            return ToolCallFinished(
                call_id=call_id,
                name=name,
                # 只有 success 才算真正完成；partial 仍会把摘要给模型，
                # 但审计与事件都不该把它记成「通过」。
                ok=artifact.status == "success",
                rejected=False,
                decision=artifact.decision,
                duration_ms=artifact.duration_ms,
                level="探索子智能体",
                preview=preview,
            )

        # 未提供 artifact 的工具：只能从文本粗判成败。新工具都应带 artifact。
        return ToolCallFinished(
            call_id=call_id,
            name=name,
            ok=not content.startswith(_FAILURE_MARKERS),
            preview=preview,
        )

    @staticmethod
    def _subagent_finished(artifact: SubAgentArtifact) -> SubAgentFinished:
        """把子智能体 artifact 直接映射成结束事件（含 token 与耗时）。"""
        return SubAgentFinished(
            agent_id=artifact.agent_id,
            status=artifact.status,
            summary=artifact.summary,
            relevant_files=list(artifact.relevant_files),
            findings=list(artifact.findings),
            input_tokens=artifact.input_tokens,
            output_tokens=artifact.output_tokens,
            duration_ms=artifact.duration_ms,
        )

    @staticmethod
    def _review(raw: dict[str, Any]) -> ReviewFinished:
        """把审查结果 dict 映射成 ReviewFinished，findings 归一化空白。"""
        findings = [
            " ".join(
                f"[{f.get('severity', '')}] {f.get('location', '')} {f.get('message', '')}".split()
            )
            for f in (raw.get("findings") or [])
        ]
        return ReviewFinished(
            status=str(raw.get("status", "skipped")),
            blocked=_review_blocked(raw),
            summary=str(raw.get("summary", "")),
            findings=findings,
        )

    @staticmethod
    def _verification(raw: dict[str, Any]) -> Verification:
        """把验证结果 dict 映射成 Verification；ok 走与审计同源的三态口径。"""
        issues = [
            " ".join(f"{i.get('location', '')} {i.get('message', '')}".split())
            for i in (raw.get("issues") or [])
        ]
        return Verification(
            status=str(raw.get("status", "skipped")),
            command=str(raw.get("command", "")),
            # 与审计同源：都用三态口径，两边的结论必须一致
            ok=_verification_verdict(raw),
            summary=str(raw.get("summary", "")),
            issues=issues,
            failed_tests=[str(t) for t in (raw.get("failed_tests") or [])],
        )

    @staticmethod
    def _file_changed(message: Any) -> FileChanged | None:
        """从单文件 artifact 生成 FileChanged；非变更/失败操作返回 None。"""
        artifact = parse_artifact(getattr(message, "artifact", None))
        if not isinstance(artifact, FileArtifact):
            return None
        if not artifact.ok or artifact.action not in MUTATING_FILE_ACTIONS:
            return None
        return FileChanged(
            path=artifact.path,
            action=artifact.action,
            added=artifact.added,
            removed=artifact.removed,
            diff=_bounded_diff(artifact.diff),
            snapshot_id=artifact.snapshot_id,
        )

    def _file_changes(self, message: Any) -> list[FileChanged]:
        """一个工具结果涉及的所有文件改动。

        单文件工具返回 FileArtifact；`file_edit_many` 返回带 `file_changes`
        的 CallArtifact —— 否则批量编辑只有一条 tool_call，前端看不到逐文件
        的 ✎ 行，审计里也没有逐文件的 file_change。
        """
        artifact = parse_artifact(getattr(message, "artifact", None))
        if isinstance(artifact, FileArtifact):
            changed = self._file_changed(message)
            return [changed] if changed is not None else []
        if isinstance(artifact, CallArtifact) and artifact.ok:
            changes: list[FileChanged] = []
            for raw in artifact.file_changes:
                if not isinstance(raw, dict):
                    continue
                action = str(raw.get("action", ""))
                path = str(raw.get("path", ""))
                if not path or action not in MUTATING_FILE_ACTIONS:
                    continue
                changes.append(
                    FileChanged(
                        path=path,
                        action=action,
                        added=int(raw.get("added", 0) or 0),
                        removed=int(raw.get("removed", 0) or 0),
                        diff=_bounded_diff(str(raw.get("diff", "") or "")),
                        snapshot_id=str(raw.get("snapshot_id") or "") or None,
                    )
                )
            return changes
        return []
