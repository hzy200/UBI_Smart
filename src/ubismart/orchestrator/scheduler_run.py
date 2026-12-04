"""scheduler 的运行态：把原闭包拆成可测试的 SchedulerRun 类。

行为与旧 `make_scheduler_node` 内部实现保持一致：ready 堆、in-flight、
限流退避、预算、合并队列、重试与动态提议都不改语义。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.config import get_stream_writer

from ubismart.config import Settings
from ubismart.llm.ratelimit import GLOBAL_LIMITER
from ubismart.orchestrator.budget import BudgetGuard
from ubismart.orchestrator.contracts import WorkerResult
from ubismart.orchestrator.control_checkpoint import ControlCheckpointStore
from ubismart.orchestrator.estimator import (
    EstimationStore,
    role_models_from_settings,
)
from ubismart.orchestrator.graph import mark_blocked
from ubismart.orchestrator.merge import preflight_patch_paths
from ubismart.orchestrator.merge_journal import MergeJournal
from ubismart.orchestrator.merge_queue import MergeQueue
from ubismart.orchestrator.scheduler_budget import SchedulerBudgetMixin
from ubismart.orchestrator.scheduler_dispatch import SchedulerDispatchMixin
from ubismart.orchestrator.scheduler_exec import SchedulerExecMixin
from ubismart.orchestrator.scheduler_gates import SchedulerGatesMixin
from ubismart.orchestrator.scheduler_merge import SchedulerMergeMixin
from ubismart.orchestrator.scheduler_plan import (
    wire_implement_dependents,
)
from ubismart.orchestrator.scheduling import (
    RateLimitState,
    TokenBudget,
    is_retryable,
)
from ubismart.orchestrator.workers import WorkerRunner
from ubismart.platform.blocking import run_blocking
from ubismart.platform.concurrency import (
    AsyncLeasePool,
    ConcurrencyGovernor,
)
from ubismart.sandbox.wsl_exec import WslSandbox
from ubismart.session.steering import SteeringController
from ubismart.session.worker_journal import (
    WorkerJournal,
    parse_roles,
    request_fingerprint,
    workspace_fingerprint,
)
from ubismart.tools.testrun import run_verification

# 有 steering 控制器时，调度循环至少每隔这么久醒来一次检查用户指令。
# 任务本身可能跑很久，不轮询会让 pause 一直等到下一个任务完成才生效。
_STEERING_POLL_S = 1.0


class SchedulerRun(
    SchedulerBudgetMixin,
    SchedulerMergeMixin,
    SchedulerDispatchMixin,
    SchedulerExecMixin,
    SchedulerGatesMixin,
):
    """单次 scheduler 节点的运行态。

    持有 ready 堆、in-flight、预算、合并队列、波次门与检查点等所有可变状态，
    `run()` 是事件驱动主循环。职责按 mixin 拆分，避免巨型类，但运行态只在
    本类 `__init__` 持有。
    """

    def __init__(
        self,
        state: dict[str, Any],
        config: RunnableConfig,
        *,
        worker_runner: WorkerRunner,
        settings: Settings,
        sandbox: WslSandbox | None = None,
        root: str = "",
        steering: SteeringController | None = None,
        governor: ConcurrencyGovernor | None = None,
        patch_reviewer: (
            Callable[
                [dict[str, Any], str, RunnableConfig | None],
                Awaitable[dict[str, Any]],
            ]
            | None
        ) = None,
        sub_runner: Any = None,
    ) -> None:
        """保存调度状态、配置、worker 运行器与可选治理组件。"""
        self.state = state
        self.config = config
        self.worker_runner = worker_runner
        self.settings = settings
        self.sandbox = sandbox
        self.root = root
        self.steering = steering
        self.governor = governor
        self.patch_reviewer = patch_reviewer

        self.thread_id = str(
            (((config or {}).get("configurable")) or {}).get(
                "thread_id", ""
            )
        )
        self.request = str(state.get("request") or "")
        self.depth = int(state.get("sub_depth", 0) or 0)
        self.suppress_events = bool(state.get("suppress_events"))
        self.sub_runner = sub_runner
        self.session_brief = str(state.get("session_brief") or "")
        recovery_notice = str(
            state.get("recovery_notice") or ""
        ).strip()
        if recovery_notice:
            self.session_brief = (
                f"{recovery_notice}\n\n{self.session_brief}"
                if self.session_brief
                else recovery_notice
            )
        self.cwd = str(state.get("cwd", ""))
        self.knowledge_run_id = str(state.get("knowledge_run_id") or "")
        self.change_contract = dict(state.get("change_contract") or {})
        self.wave_gates = [
            dict(item)
            for item in (state.get("wave_gates") or [])
            if isinstance(item, dict)
        ]
        self.interface_first = bool(
            getattr(settings, "deep_workflows_enabled", False)
            and getattr(settings, "interface_first_writes", False)
            and len(self.change_contract.get("waves") or []) > 1
        )

        self.tasks = [dict(task) for task in (state.get("tasks") or [])]
        self.status = dict(state.get("task_status") or {})
        self.attempts = dict(state.get("task_attempts") or {})
        self.results = list(state.get("worker_results") or [])
        self.round_no = int(state.get("orchestrator_round", 0))
        self.seen = int(state.get("task_extensions_seen", 0))
        self.applied: list[dict[str, Any]] = []
        self.extension_errors: list[str] = []
        self.dirty = bool(state.get("dirty"))
        self.run_dirty = bool(state.get("run_dirty"))
        self.pending_verification = bool(
            state.get("pending_verification")
        )
        self.scheduler_deadline = float(
            state.get("scheduler_deadline") or 0.0
        )
        self.worktrees_pruned = bool(state.get("worktrees_pruned"))
        self.merged_paths = {
            str(path).strip()
            for path in (state.get("merged_paths") or [])
            if str(path).strip()
        }
        # 本 run 已合并状态的临时 commit；所有顺序/晚启动 implement 共享它。
        self.worktree_base = str(state.get("worktree_base") or "").strip()
        self._base_lock = asyncio.Lock()
        self.merge_batches = [
            dict(item)
            for item in (state.get("merge_batches") or [])
            if isinstance(item, dict)
        ][-20:]
        if self.scheduler_deadline <= 0:
            seconds = int(settings.orchestrator_run_deadline_s or 0)
            self.scheduler_deadline = (
                time.monotonic() + seconds if seconds > 0 else 0.0
            )

        wire_implement_dependents(self.tasks)
        self.by_id = {str(task["id"]): task for task in self.tasks}

        # 边界重入时只恢复可重试的失败；确定性失败（没有 write_scope、
        # 工作区不干净等）重跑同一任务没有意义。
        latest: dict[str, dict[str, Any]] = {}
        for result in self.results:
            result_task_id = str(result.get("task_id", ""))
            previous = latest.get(result_task_id)
            if previous is None or int(
                result.get("attempt", 1) or 1
            ) >= int(previous.get("attempt", 1) or 1):
                latest[result_task_id] = result
        for task in self.tasks:
            task_id = str(task["id"])
            if (
                self.status.get(task_id) == "failed"
                and self.attempts.get(task_id, 0)
                <= settings.orchestrator_task_retries
                and (
                    latest.get(task_id) is None
                    or is_retryable(latest[task_id])
                )
            ):
                self.status[task_id] = "pending"

        # worker journal：崩溃/resume 后复用上一轮已完成的只读结果。
        # 必须在 mark_blocked 之前恢复，否则被依赖的任务会被误标 blocked。
        self.reused_records: list[dict[str, Any]] = []
        summary = dict(state.get("repo_summary") or {})
        self._journal_roles = parse_roles(
            settings.worker_journal_roles,
            default=("explore", "review"),
        )
        self._journal_allow_statuses = {"success"} | (
            {"partial"}
            if settings.worker_journal_reuse_partial
            else set()
        )
        self._journal_request_hash = request_fingerprint(self.request)
        self._journal_workspace_hash = workspace_fingerprint(summary)
        journal_ready = bool(
            settings.worker_journal_enabled
            and (
                not settings.worker_journal_require_clean_git
                or (
                    summary.get("git")
                    and summary.get("git_root")
                    and summary.get("git_clean")
                    and summary.get("git_head")
                )
            )
        )
        self.worker_journal = WorkerJournal(
            Path(settings.resolved_audit_dir) / "worker_journal.jsonl",
            enabled=journal_ready,
            max_bytes=settings.worker_journal_max_bytes,
        )
        if self.worker_journal.enabled:
            self._restore_reused_results()
        self.status = mark_blocked(self.tasks, self.status)

        self.worker_pool = (
            governor.worker
            if governor is not None
            else AsyncLeasePool(
                "worker",
                max(
                    1,
                    int(settings.orchestrator_max_concurrent_workers),
                ),
                max_waiters=int(
                    getattr(settings, "concurrency_max_waiters", 128) or 0
                ),
            )
        )
        self.max_limit = max(1, int(self.worker_pool.limit))
        self.worker_timeout = float(
            getattr(
                settings, "concurrency_worker_timeout_s", 60.0
            )
            or 60.0
        )
        self.rate_limit = RateLimitState(
            max_limit=self.max_limit,
            backoff_base=settings.orchestrator_rate_limit_backoff_s,
        )
        self.rate_limit.restore(state.get("scheduler_rate_limit"))
        budget_limit = int(
            state.get("token_budget_limit")
            or settings.orchestrator_total_tokens
        )
        self.budget = TokenBudget(budget_limit, self.results)
        self.budget_guard = BudgetGuard.from_settings(
            settings,
            results=self.results,
            scheduler_deadline=self.scheduler_deadline,
            token_spent=self.budget.spent,
            token_reserved=self.budget.reserved,
            token_limit=self.budget.limit,
            wall_limit_ms=(
                int(state.get("wall_limit_ms") or 0) or None
            ),
        )
        self.budget_warning_emitted: set[str] = set()
        self.budget_abort: dict[str, Any] = dict(
            state.get("budget_abort") or {}
        )
        self.estimation_card = dict(state.get("estimation_card") or {})
        self.gate = dict(self.estimation_card.get("gate") or {})
        self.control_store = ControlCheckpointStore(
            Path(settings.resolved_audit_dir) / "control_checkpoints",
            enabled=bool(
                getattr(
                    settings,
                    "orchestration_control_checkpoints",
                    True,
                )
            ),
        )
        self.control_checkpoints = [
            dict(item)
            for item in (state.get("control_checkpoints") or [])
            if isinstance(item, dict)
        ][-20:]
        self.phase_gate_done: set[int] = set()
        # 波次 gate 在后台 task 里运行；只阻塞下一波 implement。
        self.gate_tasks: dict[
            int, asyncio.Task[tuple[str, Any]]
        ] = {}
        self.gate_future_stage: dict[
            asyncio.Task[tuple[str, Any]], int
        ] = {}
        self.phase_gates = False
        self.stage_token_limit = 0
        self.action_counts: dict[str, int] = {}
        self.loop_abort: dict[str, Any] = dict(
            state.get("loop_abort") or {}
        )
        self.estimation_store = EstimationStore(
            Path(settings.resolved_audit_dir) / "estimates.jsonl",
            enabled=bool(
                getattr(settings, "orchestrator_estimation_enabled", True)
            ),
        )
        self.estimation_task_type = str(
            state.get("workflow") or "direct"
        )
        self.estimation_model = str(
            getattr(settings, "orchestrator_worker_model", "")
            or getattr(settings, "deepseek_model", "")
        )
        self.role_models = role_models_from_settings(settings)
        # 历史用量用于复杂度/失败率驱动的模型升级；run() 里按需加载。
        self.model_history: list[dict[str, Any]] = []
        stages = self._stages()
        self.phase_gates = bool(
            self.gate.get("phase_gates")
        ) and len(stages) > 1
        if self.phase_gates and self.budget.limit > 0 and stages:
            self.stage_token_limit = max(
                1, self.budget.limit // len(stages)
            )
        self.merge_journal = MergeJournal(sandbox, root)
        self.merge_queue = MergeQueue(self.merge_journal)
        # 已完成 implement 的补丁真实路径；增量合并的判定依据。
        self.merge_paths: dict[str, list[str]] = {}
        self.token_budget_exhausted = False
        # 每个任务的硬 token 切片（来自全局预算预留）；worker 到顶即停。
        self.task_budget: dict[str, int] = {}
        self.ready: list[tuple[int, int, str]] = []
        self.ready_at: dict[str, float] = {}
        self.queued: set[str] = set()
        self.seq = 0
        self.in_flight: dict[str, asyncio.Task[WorkerResult]] = {}
        self.future_task: dict[asyncio.Task[WorkerResult], str] = {}
        self.queued_at: dict[str, float] = {}
        self.started_keys: set[str] = set()
        self.stop = False
        self.blocked_emitted: set[str] = set()
        self.completed_since_boundary = 0
        self.checkpoint_every = max(
            1, int(settings.orchestrator_checkpoint_every or 1)
        )
        if self.gate.get("checkpoint_granularity") == "fine":
            self.checkpoint_every = 1
        elif self.gate.get("checkpoint_granularity") == "normal":
            self.checkpoint_every = min(self.checkpoint_every, 2)
        self.max_pending_merges = max(
            1, int(settings.orchestrator_max_pending_merges or 1)
        )

        for result in self.results[self.seen :]:
            self.consume_proposals(result)
        self.seen = len(self.results)

    # ------------------------------------------------------------------
    # 基础
    # ------------------------------------------------------------------
    def cancelled(self) -> bool:
        """用户是否请求取消当前 thread；无 steering 时恒为 False。"""
        return bool(
            self.steering is not None
            and self.steering.cancel_requested(self.thread_id)
        )

    def emit(self, payload: dict[str, Any]) -> None:
        """向父图/前端推一个 custom 事件。

        子编排器 `suppress_events=True` 时直接丢弃——子只能向父交 SubResult，
        不能把子事件/卡片推进 Root 流。无 stream writer（单测直调）或前端已
        断开时静默返回，不让 UI 问题拖垮调度。
        """
        # 子编排器只向父控制面交 SubResult；绝不能把子事件/卡片推到 Root 流。
        if self.suppress_events:
            return
        try:
            writer = get_stream_writer()
        except Exception:  # noqa: BLE001 - 单测直接调用节点时没有 writer
            return
        try:
            writer(payload)
        except Exception:  # noqa: BLE001 - 前端断开不拖垮调度
            pass




    # ------------------------------------------------------------------
    # ready / 预算
    # ------------------------------------------------------------------































    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------






    async def _ensure_merge_paths(self) -> None:
        """预解析待合并补丁的真实路径；失败的不缓存，触发保守回退。"""
        if self.sandbox is None or not self.root:
            return
        for record in self.merge_queue.pending:
            task_id = str(record.get("task_id", ""))
            if task_id in self.merge_paths:
                continue
            patch_path = str(record.get("patch_path") or "")
            if not patch_path:
                continue
            paths, error = await run_blocking(
                preflight_patch_paths, self.sandbox, patch_path, self.root
            )
            if not error and paths:
                self.merge_paths[task_id] = paths




























    async def _run_wave_gate(
        self, stage: int, tests: tuple[str, ...]
    ) -> tuple[str, Any]:
        """在后台跑某一波次的受影响测试，返回 (outcome, payload)。

        只跑 `tests`（不扩成全量套件），外层用 gate_timeout 兜底；可被取消/
        deadline 打断。结果由 `_collect_wave_gates` 统一解释。
        """
        verify_timeout = int(
            getattr(self.settings, "verify_timeout", 0) or 0
        )
        return await self._await_with_cancel(
            lambda: run_blocking(
                run_verification,
                self.sandbox,
                self.root,
                allow_manifest=False,
                only=tests,
                timeout=verify_timeout or None,
            ),
            wait_budget_s=self.gate_timeout(),
        )




    # ------------------------------------------------------------------
    # 主循环与结果
    # ------------------------------------------------------------------
    async def run(self) -> dict[str, Any]:
        """事件驱动主循环：派发 → 等待完成/gate → 合并 → 边界检查。

        完成即解锁依赖，不等整批。只有待消费用户指令、deadline 或预算耗尽才
        停派发并 drain。返回写回父图/状态的增量字典（任务、结果、预算、合并
        批次、检查点等）。
        """
        if not self.tasks:
            return self._no_tasks_result()
        if self.settings.orchestrator_estimation_enabled:
            try:
                self.model_history = await run_blocking(
                    self.estimation_store.load
                )
            except Exception:  # noqa: BLE001 - 历史缺失不阻断调度
                self.model_history = []
        await self._restore_progress()
        # 边界重入时，__init__ 可能已经把依赖失败的 pending 标成 blocked；
        # 补发事件（event_map 按 task_id 去重）。
        for task_id, value in self.status.items():
            if value == "blocked":
                task = self.by_id.get(task_id) or {}
                self.emit_blocked(
                    task_id,
                    str(
                        task.get("blocked_reason")
                        or "依赖任务失败或被阻塞"
                    ),
                )
        # 复用结果也要让事件层/审计层看到一次“完成”，否则 resume 后
        # 前端会少掉这些任务。token 已清零，不会污染本轮成本。
        for record in self.reused_records:
            self.emit({"type": "worker_finished", "result": record})
        # 上次运行被 kill 时 worktree 清理没机会执行；此刻还没有 implement
        # 在飞（`prune_orphan_worktrees` 会 rm -rf 整个目录），可以安全清残留。
        if (
            self.settings.orchestrator_write_enabled
            and self.sandbox is not None
            and self.root
            and not self.worktrees_pruned
        ):
            from ubismart.orchestrator.implement import (
                prune_orphan_worktrees,
            )

            await run_blocking(
                prune_orphan_worktrees, self.sandbox, self.root
            )
            self.worktrees_pruned = True
        if self.state.get("steering_cancelled"):
            for task in self.tasks:
                if (
                    self.status.get(str(task["id"]), "pending")
                    == "pending"
                ):
                    self.status[str(task["id"])] = "cancelled"
            return self._cancelled_result()

        while True:
            if self.cancelled():
                await self.abort_pending(
                    pending_status="cancelled",
                    discard_reason="用户取消，未合并",
                    abandon_reason="已按用户要求取消",
                    timed_out=False,
                )
                break

            # 任何待消费指令（pause/add/replan/...）都需要回到
            # steering_dispatch 处理；这里先停止新派发，等在飞任务 drain。
            if await self._steering_pending():
                self.stop = True

            # 预算耗尽只停止“新派发”；在飞任务仍按原有语义收尾：
            # 只读被取消，implement 跑完并合并。真正的 wall deadline 由下面
            # asyncio.wait 的超时分支统一 abort。
            self.check_budget()
            self.refresh_ready()
            now = time.monotonic()
            self.rate_limit.note_global_wait(
                GLOBAL_LIMITER.global_remaining(), now=now
            )
            self.age_ready(now)
            self.dispatch_ready(now)

            await self._schedule_wave_gates()
            if self.stop and not self.in_flight:
                self._abort_wave_gates("调度停止")
                break

            wait_tasks = set(self.in_flight.values()) | set(
                self.gate_tasks.values()
            )
            if not wait_tasks:
                now = time.monotonic()
                remaining = self.rate_limit.wait_remaining(now)
                if remaining > 0:
                    await asyncio.sleep(min(remaining, 1.0))
                    continue
                break

            timeout = None
            timeouts: list[float] = []
            if self.scheduler_deadline:
                timeouts.append(
                    max(
                        0.0,
                        self.scheduler_deadline - time.monotonic(),
                    )
                )
            cooldown = self.rate_limit.wait_remaining()
            if cooldown > 0:
                timeouts.append(cooldown)
            if self.steering is not None:
                # 长任务运行期间也要能及时看到 pause/add/replan。
                timeouts.append(_STEERING_POLL_S)
            if timeouts:
                timeout = min(timeouts)
            done, _pending = await asyncio.wait(
                wait_tasks,
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                if (
                    self.scheduler_deadline
                    and time.monotonic()
                    >= self.scheduler_deadline
                ):
                    await self.abort_pending(
                        pending_status="blocked",
                        discard_reason="编排 deadline 到期，未合并",
                        abandon_reason="编排 deadline 到期",
                        timed_out=True,
                    )
                    break
                continue

            gate_done = {
                task for task in done if task in self.gate_future_stage
            }
            worker_done = done - gate_done
            if worker_done:
                await self.drain_completed(worker_done)
                self.check_budget()

                # 增量开启时这里会合并与在飞任务无交集的已完成补丁；
                # 关闭时内部仍退回"无在飞 implement 才 flush"。
                await self.flush_merges()
            if not await self._collect_wave_gates():
                break
            if not await self._check_phase_gates():
                break
            await self._schedule_wave_gates()
            if self.stop and not self.in_flight:
                self._abort_wave_gates("调度停止")
                break

        # 主循环结束后不应残留后台 gate task。
        for task in self.gate_tasks.values():
            task.cancel()
        self.gate_tasks.clear()
        self.gate_future_stage.clear()

        if self.merge_queue:
            if self.cancelled() or self.implement_active():
                self.discard_merges("同批 implement 未完成，未合并")
            else:
                await self.flush_merges(force_all=True)

        self.status = mark_blocked(self.tasks, self.status)
        self.refresh_ready()
        if not self.in_flight:
            pending_left = [
                str(task["id"])
                for task in self.tasks
                if self.status.get(str(task["id"]), "pending")
                == "pending"
            ]
            if pending_left and not self.ready:
                for task_id in pending_left:
                    self.status[task_id] = "blocked"
                    task = self.by_id.get(task_id) or {}
                    task["blocked_reason"] = "依赖未满足或收尾时仍不可派发"
                    self.emit_blocked(
                        task_id, str(task["blocked_reason"])
                    )

        if self.stop and self.budget_abort:
            # 在飞任务可能在停止派发之后才完成；收尾时刷新一次，保证
            # “已完成部分”包含它们。
            self._record_budget_abort(
                str(self.budget_abort.get("reason") or "预算耗尽")
            )

        pending_any = any(
            self.status.get(str(task["id"]), "pending") == "pending"
            for task in self.tasks
        )
        scheduler_continue = bool(
            pending_any and not self.cancelled()
        )
        if (
            self.scheduler_deadline
            and time.monotonic() >= self.scheduler_deadline
        ):
            scheduler_continue = False

        return {
            "tasks": self.tasks,
            "task_status": self.status,
            "task_attempts": self.attempts,
            "worker_results": self.results,
            "orchestrator_round": self.round_no + 1,
            "worktrees_pruned": self.worktrees_pruned,
            "merged_paths": sorted(self.merged_paths),
            "worktree_base": self.worktree_base,
            "merge_batches": self.merge_batches,
            "task_extensions_seen": self.seen,
            "task_extensions_applied": self.applied,
            "task_extension_errors": self.extension_errors,
            "dirty": self.dirty,
            "run_dirty": self.run_dirty,
            "pending_verification": self.pending_verification,
            "scheduler_deadline": self.scheduler_deadline,
            "scheduler_rate_limit": self.rate_limit.snapshot(),
            "token_budget_limit": self.budget.limit,
            "token_budget_spent": self.budget.spent,
            "token_budget_reserved": self.budget.reserved,
            "token_budget_exhausted": self.token_budget_exhausted,
            "budget_snapshot": self.budget_status().snapshot.as_dict(),
            "budget_abort": dict(self.budget_abort),
            "change_contract": self.change_contract,
            "wave_gates": self.wave_gates,
            "control_checkpoints": self.control_checkpoints,
            "loop_abort": dict(self.loop_abort),
            "scheduler_done": not scheduler_continue,
            "scheduler_continue": scheduler_continue,
        }

    def _no_tasks_result(self) -> dict[str, Any]:
        """空任务图的收尾结果：直接标记完成，不进入调度循环。"""
        return {
            "scheduler_done": True,
            "scheduler_continue": False,
            "scheduler_deadline": self.scheduler_deadline,
            "task_extensions_applied": self.applied,
            "task_extension_errors": self.extension_errors,
            "task_extensions_seen": self.seen,
            "scheduler_rate_limit": self.rate_limit.snapshot(),
        }

    def _cancelled_result(self) -> dict[str, Any]:
        """启动即被取消时的收尾结果：带回取消后的 task_status。"""
        return {
            "scheduler_done": True,
            "scheduler_continue": False,
            "scheduler_deadline": self.scheduler_deadline,
            "task_extensions_applied": self.applied,
            "task_extension_errors": self.extension_errors,
            "task_extensions_seen": self.seen,
            "scheduler_rate_limit": self.rate_limit.snapshot(),
            "task_status": self.status,
        }

