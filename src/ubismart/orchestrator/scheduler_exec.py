"""单个任务的执行、恢复与终态：从 `scheduler_run.py` 拆出的 SchedulerExecMixin。

纯职责归类，方法体未改动；运行态仍由 `SchedulerRun.__init__` 持有。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ubismart.knowledge.store import knowledge_context
from ubismart.llm.ratelimit import GLOBAL_LIMITER
from ubismart.orchestrator.contracts import WorkerResult
from ubismart.orchestrator.graph import mark_blocked, validate_proposals
from ubismart.orchestrator.model_policy import should_escalate
from ubismart.orchestrator.scheduler_plan import (
    retry_context,
    task_depth,
)
from ubismart.orchestrator.scheduling import (
    ROLE_TOKEN_FLOOR,
    is_retryable,
    task_priority,
)
from ubismart.platform.blocking import run_blocking
from ubismart.platform.concurrency import (
    ResourceTimeout,
)
from ubismart.session.worker_journal import (
    task_fingerprint,
)


class SchedulerExecMixin:
    """单个任务的执行、恢复与终态。

    覆盖：worker 槽位获取、父预算切片、worktree 基线、嵌套子编排器、
    取消/deadline 协作、重试与 finalize。运行态由 `SchedulerRun` 持有。
    """

    def emit_blocked(self, task_id: str, reason: str) -> None:
        """发出 task_blocked 事件（按 task_id 幂等，避免重复刷屏）。"""
        if not task_id or task_id in self.blocked_emitted:
            return
        self.blocked_emitted.add(task_id)
        task = self.by_id.get(task_id) or {}
        if not task.get("blocked_reason"):
            task["blocked_reason"] = reason
        self.emit(
            {
                "type": "task_blocked",
                "task_id": task_id,
                "role": str(task.get("role", "")),
                "reason": reason,
            }
        )

    def detect_repeat_actions(self, record: dict[str, Any]) -> None:
        """同一任务的 (tool, args) 重复到上限即熔断，防止分形版重试黑洞。"""
        limit = int(
            getattr(
                self.settings,
                "orchestrator_repeat_action_limit",
                3,
            )
            or 0
        )
        if limit <= 0 or self.loop_abort:
            return
        for call in record.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or call.get("tool") or "")
            if not name:
                continue
            args = call.get("args") or {}
            # 按任务隔离：不同 worker 读同一个文件/搜同一个词是正常并行，
            # 不是同一个任务在原地打转。只有同一任务的相同动作才算重复。
            try:
                material = json.dumps(
                    [str(record.get("task_id", "")), name, args],
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                )
            except (TypeError, ValueError):
                material = f"{record.get('task_id', '')}:{name}:{args!r}"
            digest = hashlib.sha1(
                material.encode("utf-8")
            ).hexdigest()[:16]
            count = self.action_counts.get(digest, 0) + 1
            self.action_counts[digest] = count
            if count < limit:
                continue
            self.loop_abort = {
                "reason": f"重复动作 {name} 达到 {count} 次",
                "task_id": str(record.get("task_id", "")),
                "tool": name,
                "count": count,
            }
            self.stop = True
            self._block_pending("重复动作熔断，未派发")
            self.emit(
                {
                    "type": "loop_detected",
                    "task_id": str(record.get("task_id", "")),
                    "tool": name,
                    "count": count,
                    "reason": self.loop_abort["reason"],
                }
            )
            return

    def consume_proposals(self, result: dict[str, Any]) -> None:
        """采纳 worker 提议的只读任务（每个 worker 最多 2 个）。

        经 `validate_proposals` 校验角色/去重/依赖/总量/无环后才入队；新任务
        继承提议者的 stage，并立即标 pending 参与调度。
        """
        # 熔断已经停止派发；此时再采纳提议只会把新任务留给下一次调用，
        # 让“已熔断”名不副实。
        if self.loop_abort:
            return
        if result.get("status") not in {"success", "partial"}:
            return
        proposals = (result.get("proposed_tasks") or [])[:2]
        if not proposals:
            return
        new_tasks, errors = validate_proposals(
            proposals,
            existing=self.tasks,
            max_total=self.settings.orchestrator_max_tasks,
        )
        self.extension_errors.extend(errors)
        proposer = self.by_id.get(str(result.get("task_id", ""))) or {}
        try:
            proposer_stage = max(0, int(proposer.get("stage", 0) or 0))
        except (TypeError, ValueError):
            proposer_stage = 0
        for task in new_tasks:
            task["depth"] = task_depth(
                self.tasks, str(task["id"])
            )
            task["stage"] = proposer_stage
            self.tasks.append(task)
            self.by_id[str(task["id"])] = task
            self.status[str(task["id"])] = "pending"
            self.applied.append(task)

    async def _await_with_cancel(
        self,
        factory: Callable[[], Awaitable[Any]],
        *,
        wait_budget_s: float,
        poll: float = 0.2,
    ) -> tuple[str, Any]:
        """等待一个可取消的工作项，并在等待期间轮询用户取消与 deadline。

        返回 `(outcome, payload)`，outcome 为 ok / error / timeout /
        cancelled / deadline。`asyncio.wait_for` 只取消协程；对内部还包着
        `to_thread` 的验证命令，超时后线程可能继续跑，但调度器不再被它
        拖住，也不会把它当成成功。
        """
        if self.cancelled():
            return "cancelled", None
        try:
            task = asyncio.ensure_future(factory())
        except Exception as exc:  # noqa: BLE001 - 同步抛错也按工作项失败处理
            return "error", exc

        def _consume(done: asyncio.Future[Any]) -> None:
            """消费子任务异常，避免未取回告警。"""
            if done.cancelled():
                return
            try:
                done.exception()
            except Exception:  # noqa: BLE001 - 仅消费异常，避免未取回告警
                pass

        task.add_done_callback(_consume)
        deadline = (
            time.monotonic() + wait_budget_s if wait_budget_s > 0 else 0.0
        )
        try:
            while True:
                wait_for = poll
                if deadline:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        task.cancel()
                        return "timeout", None
                    wait_for = min(poll, remaining)
                done, _ = await asyncio.wait({task}, timeout=wait_for)
                if done:
                    if task.cancelled():
                        return "cancelled", None
                    exc = task.exception()
                    if exc is not None:
                        return "error", exc
                    return "ok", task.result()
                if self.cancelled():
                    task.cancel()
                    return "cancelled", None
                if (
                    self.scheduler_deadline
                    and time.monotonic() >= self.scheduler_deadline
                ):
                    task.cancel()
                    return "deadline", None
        except BaseException:
            task.cancel()
            raise

    def _cancel_readonly_inflight(self) -> None:
        """预算耗尽时只取消只读在飞任务；implement 的补丁仍会合并。"""
        for task_id, future in list(self.in_flight.items()):
            role = str(self.by_id.get(task_id, {}).get("role", ""))
            if role != "implement":
                future.cancel()

    def _block_pending(self, reason: str) -> None:
        """把尚未派发、也不在飞的任务标 blocked（在飞 implement 保留）。"""
        for task in self.tasks:
            task_id = str(task["id"])
            if task_id in self.in_flight:
                continue
            if self.status.get(task_id, "pending") != "pending":
                continue
            self.status[task_id] = "blocked"
            task["blocked_reason"] = reason
            self.emit_blocked(task_id, reason)
        self.ready.clear()
        self.queued.clear()
        self.ready_at.clear()

    def _restore_reused_results(self) -> None:
        """把 journal 里匹配的只读结果直接回填为已完成状态。"""
        existing = {
            str(result.get("task_id", "")) for result in self.results
        }
        for task in self.tasks:
            task_id = str(task["id"])
            if self.status.get(task_id, "pending") != "pending":
                continue
            if task_id in existing or task.get("retry_context"):
                continue
            role = str(task.get("role", ""))
            if role not in self._journal_roles:
                continue
            entry = self.worker_journal.lookup(
                thread_id=self.thread_id,
                request_hash=self._journal_request_hash,
                task_hash=task_fingerprint(task),
                workspace_hash=self._journal_workspace_hash,
                allow_statuses=self._journal_allow_statuses,
            )
            if not entry:
                continue
            result = dict(entry.get("result") or {})
            if not result:
                continue
            result["task_id"] = task_id
            result["reused"] = True
            result["attempt"] = int(self.attempts.get(task_id, 1) or 1)
            result["input_tokens"] = 0
            result["output_tokens"] = 0
            result["duration_ms"] = 0
            result["llm_ms"] = 0
            result["tool_ms"] = 0
            result["tool_calls"] = []
            result["proposed_tasks"] = []
            result["budget_used"] = {}
            self.results.append(result)
            self.status[task_id] = str(
                result.get("status", "success")
            )
            self.attempts[task_id] = max(
                int(self.attempts.get(task_id, 0) or 0),
                int(entry.get("attempt", 1) or 1),
            )
            self.reused_records.append(result)

    async def _journal_completed(
        self, record: dict[str, Any]
    ) -> None:
        """把成功的只读结果写入 worker journal，供崩溃/resume 复用。

        implement 永不写入：其 worktree/patch 可能过期。复用记录与不允许的
        状态也跳过，避免把不可信结果当缓存。
        """
        if not self.worker_journal.enabled:
            return
        role = str(record.get("role", ""))
        # 补丁/worktree 可能已经过期，implement 永不写入复用日志。
        if role == "implement" or role not in self._journal_roles:
            return
        if record.get("reused"):
            return
        status = str(record.get("status", ""))
        if status not in self._journal_allow_statuses:
            return
        task = self.by_id.get(str(record.get("task_id", "")))
        if task is None:
            return
        await run_blocking(
            self.worker_journal.record,
            thread_id=self.thread_id,
            request_hash=self._journal_request_hash,
            task_hash=task_fingerprint(task),
            workspace_hash=self._journal_workspace_hash,
            role=role,
            status=status,
            attempt=int(record.get("attempt", 1) or 1),
            result=record,
        )

    async def run_one(self, task: dict[str, Any]) -> WorkerResult:
        """执行一个任务并返回结构化 WorkerResult。

        流程：取 worker 槽位 → 计算升级与预算硬切片（一律夹到父预算）→
        需要时生成/复用临时 worktree 基线 → 调 worker runner（或子编排器）。
        槽位超时、外层超时、异常等都转成失败结果，不向上抛，保证调度循环
        始终能拿到一条记录。副作用由具体 runner 承担。
        """
        task_id = str(task["id"])
        role = str(task.get("role", "explore"))
        worker_id = f"{role}:{task_id}"
        attempt = self.attempts.get(task_id, 1)
        started_wait = self.queued_at.get(
            task_id, time.monotonic()
        )
        try:
            lease = await self.worker_pool.acquire(
                priority=task_priority(task),
                timeout=self.worker_timeout,
            )
        except ResourceTimeout as exc:
            result = WorkerResult(
                task_id=task_id,
                role=role,
                worker_id=worker_id,
                goal=str(task.get("goal", "")),
                status="failed",
                summary=f"等待 worker 槽位超时：{exc}",
                error=str(exc),
            )
            result.attempt = attempt
            result.queue_wait_ms = 0
            result.priority = task_priority(task)
            result.depth = int(task.get("depth", 0))
            return result
        async with lease:
            queue_wait_ms = int(
                (time.monotonic() - started_wait) * 1000
            )
            self.emit(
                {
                    "type": "worker_started",
                    "worker_id": worker_id,
                    "task_id": task_id,
                    "role": role,
                    "goal": str(task.get("goal", "")),
                    "attempt": attempt,
                    "queue_wait_ms": queue_wait_ms,
                }
            )
            self.started_keys.add(f"{worker_id}:{attempt}")
            # 重试升级到主模型；首轮高风险 implement / 历史长尾也会直接升级。
            # attempt 必须下传：implement 的 worktree/patch 路径按 attempt 隔离，
            # 避免超时后旧线程仍在写、重试却复用了同一个目录。
            escalation = should_escalate(
                task,
                attempt=attempt,
                history=self.model_history,
                task_type=self.estimation_task_type,
                min_samples=int(
                    getattr(
                        self.settings,
                        "orchestrator_estimation_min_samples",
                        5,
                    )
                    or 5
                ),
            )
            worker_task = {
                **task,
                "escalate": escalation.escalate,
                "escalation_reason": escalation.reason,
                "attempt": attempt,
            }
            try:
                reserve_tokens = int(self.task_budget.get(task_id, 0) or 0)
                explicit_tokens = int(task.get("max_tokens") or 0)
            except (TypeError, ValueError):
                reserve_tokens = explicit_tokens = 0
            self.budget_guard.refresh_tokens(
                spent=self.budget.spent, reserved=self.budget.reserved
            )
            # 模型给的预算字段一律夹到父预算：既不能超过本次派发切片，
            # 也不能超过父的剩余额度。切片是父分配的，模型无权放大。
            remaining_tokens = self.budget_guard.remaining_tokens()
            if explicit_tokens > 0:
                if reserve_tokens > 0:
                    explicit_tokens = min(explicit_tokens, reserve_tokens)
                if remaining_tokens is not None:
                    explicit_tokens = min(
                        explicit_tokens, remaining_tokens + reserve_tokens
                    )
            role_cap = self.role_token_limit(str(task.get("role", "")))
            configured_cap = int(
                getattr(self.settings, "orchestrator_task_tokens", 0) or 0
            )
            # 硬切片优先级：任务显式预算 > 角色总预算（document/vision/author）
            # > 全局单任务预算 > 角色硬下限。
            # 准入预留只是“放不放得下”的估计，**不能**直接当执行上限：
            # 项目指令本身就可能超过 explore/review 的 2k/3k 预留，直接下传
            # 会让首批 worker 在第一次响应后就被截断。
            if explicit_tokens > 0:
                hard_tokens = explicit_tokens
            elif role_cap > 0:
                hard_tokens = role_cap
            elif configured_cap > 0:
                hard_tokens = configured_cap
            elif self.budget.enabled:
                hard_tokens = max(
                    reserve_tokens,
                    ROLE_TOKEN_FLOOR.get(str(task.get("role", "")), 0),
                )
            else:
                # 总预算关闭（orchestrator_total_tokens=0）时保持“不限制”的
                # 旧语义，不额外引入单任务硬上限。
                hard_tokens = 0
            if hard_tokens > 0:
                if remaining_tokens is not None:
                    hard_tokens = max(
                        0, min(hard_tokens, remaining_tokens + reserve_tokens)
                    )
                if hard_tokens > 0:
                    worker_task["max_tokens"] = hard_tokens
            requested_timeout = task.get("timeout")
            if requested_timeout:
                try:
                    clamped_timeout = self.budget_guard.clamp_timeout(
                        float(requested_timeout)
                    )
                except (TypeError, ValueError):
                    clamped_timeout = 0.0
                if clamped_timeout > 0:
                    worker_task["timeout"] = clamped_timeout
            # 本 run 一旦合并过补丁，主工作区就是脏的。给后续 implement 一个
            # 临时 base commit（只生成一次），worktree 直接基于它，避免每个
            # worker 重复 git diff + apply。没有 merged_paths 的 stage>0/修复轮
            # 仍走旧的 seed 路径。
            needs_base = role == "implement" and bool(self.merged_paths)
            needs_seed = (
                role == "implement"
                and not needs_base
                and (
                    int(task.get("stage", 0) or 0) > 0
                    or bool(self.state.get("orchestrator_fix_mode"))
                )
            )
            if needs_base:
                base_ok, base_error = await self._ensure_worktree_base()
                if not base_ok:
                    return WorkerResult(
                        task_id=task_id,
                        role=role,
                        worker_id=worker_id,
                        goal=str(task.get("goal", "")),
                        status="failed",
                        summary=base_error,
                        error=base_error,
                        attempt=attempt,
                        queue_wait_ms=queue_wait_ms,
                    )
                if self.worktree_base:
                    worker_task = {
                        **worker_task,
                        "worktree_base": self.worktree_base,
                    }
                else:
                    # 没有沙箱/根目录可生成临时 commit（测试或降级场景）：
                    # 退回旧的 seed 路径，保持 fail-closed 语义。
                    worker_task = {
                        **worker_task,
                        "seed_from_workspace": True,
                        "baseline_paths": sorted(self.merged_paths),
                    }
            elif needs_seed:
                worker_task = {
                    **worker_task,
                    "seed_from_workspace": True,
                    "baseline_paths": sorted(self.merged_paths),
                }
            timeout = self.hard_timeout(role)
            if role == "sub_orchestrator":
                result = await self._run_sub_orchestrator(
                    task,
                    worker_id=worker_id,
                    attempt=attempt,
                    queue_wait_ms=queue_wait_ms,
                    hard_tokens=hard_tokens,
                    reserve_tokens=reserve_tokens,
                    hard_timeout_s=timeout,
                )
            else:
                try:
                    if timeout > 0:
                        with knowledge_context(self.knowledge_run_id):
                            result = await asyncio.wait_for(
                                self.worker_runner(
                                    worker_task,
                                    parent_request=self.request,
                                    session_brief=self.session_brief,
                                    cwd=self.cwd,
                                    config=self.config,
                                    cancel=self.cancelled,
                                    dependency_context=self.dependency_context(task),
                                ),
                                timeout=timeout,
                            )
                    else:
                        with knowledge_context(self.knowledge_run_id):
                            result = await self.worker_runner(
                                worker_task,
                                parent_request=self.request,
                                session_brief=self.session_brief,
                                cwd=self.cwd,
                                config=self.config,
                                cancel=self.cancelled,
                                dependency_context=self.dependency_context(task),
                            )
                except TimeoutError:
                    result = WorkerResult(
                        task_id=task_id,
                        role=role,
                        worker_id=worker_id,
                        goal=str(task.get("goal", "")),
                        status="failed",
                        summary=f"worker 外层超时（>{timeout:g}s）",
                        error=f"worker hard timeout after {timeout:g}s",
                        timed_out=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    result = WorkerResult(
                        task_id=task_id,
                        role=role,
                        worker_id=worker_id,
                        goal=str(task.get("goal", "")),
                        status="failed",
                        summary=(
                            f"worker 异常：{type(exc).__name__}: {exc}"
                        ),
                        error=str(exc),
                    )
            result.attempt = attempt
            result.queue_wait_ms = queue_wait_ms
            result.priority = task_priority(task)
            result.depth = int(task.get("depth", 0))
            return result

    async def _run_sub_orchestrator(
        self,
        task: dict[str, Any],
        *,
        worker_id: str,
        attempt: int,
        queue_wait_ms: int,
        hard_tokens: int,
        reserve_tokens: int,
        hard_timeout_s: float,
    ) -> WorkerResult:
        """派发一个嵌套子编排器，并把 SubResult 折回 WorkerResult。

        硬边界：未启用、深度触顶、父预算无可用切片都直接失败（fail closed）。
        子任务强制只读、预算以父切片为上限，`actual_cost` 回填到本结果。
        """
        task_id = str(task["id"])
        goal = str(task.get("goal", ""))
        max_depth = int(
            getattr(self.settings, "orchestrator_max_depth", 1) or 1
        )
        if self.sub_runner is None:
            return WorkerResult(
                task_id=task_id,
                role="sub_orchestrator",
                worker_id=worker_id,
                goal=goal,
                status="failed",
                summary="嵌套编排未启用或缺少规划模型",
                error="sub_orchestrator unavailable",
                attempt=attempt,
                queue_wait_ms=queue_wait_ms,
                depth=self.depth + 1,
            )
        if self.depth >= max_depth:
            return WorkerResult(
                task_id=task_id,
                role="sub_orchestrator",
                worker_id=worker_id,
                goal=goal,
                status="failed",
                summary=f"嵌套深度已达上限 {max_depth}",
                error="max depth reached",
                attempt=attempt,
                queue_wait_ms=queue_wait_ms,
                depth=self.depth + 1,
            )
        budget = int(hard_tokens or 0)
        if budget <= 0 and self.budget.enabled:
            budget = max(
                0,
                int(self.budget_guard.remaining_tokens() or 0)
                + int(reserve_tokens or 0),
            )
        if self.budget.enabled and budget <= 0:
            return WorkerResult(
                task_id=task_id,
                role="sub_orchestrator",
                worker_id=worker_id,
                goal=goal,
                status="failed",
                summary="父预算已无可用切片，拒绝派生子编排器",
                error="sub orchestrator budget exhausted",
                attempt=attempt,
                queue_wait_ms=queue_wait_ms,
                depth=self.depth + 1,
            )
        wall_ms = (
            int(hard_timeout_s * 1000) if hard_timeout_s > 0 else 0
        )
        remaining_wall = self.budget_guard.remaining_wall_ms()
        if remaining_wall is not None:
            wall_ms = min(wall_ms or remaining_wall, remaining_wall)
        try:
            sub = await asyncio.wait_for(
                self.sub_runner.run(
                    task,
                    parent_thread_id=self.thread_id,
                    cwd=self.cwd,
                    repo_summary=dict(self.state.get("repo_summary") or {}),
                    budget_tokens=budget,
                    wall_ms=wall_ms,
                    plan_version=int(
                        self.state.get("plan_version", 0) or 0
                    ),
                    depth=self.depth + 1,
                ),
                timeout=hard_timeout_s if hard_timeout_s > 0 else None,
            )
        except TimeoutError:
            return WorkerResult(
                task_id=task_id,
                role="sub_orchestrator",
                worker_id=worker_id,
                goal=goal,
                status="failed",
                summary=f"子编排器外层超时（>{hard_timeout_s:g}s）",
                error=(
                    "sub orchestrator timeout after "
                    f"{hard_timeout_s:g}s"
                ),
                attempt=attempt,
                queue_wait_ms=queue_wait_ms,
                depth=self.depth + 1,
                timed_out=True,
            )
        except Exception as exc:  # noqa: BLE001 - 子失败局部化
            return WorkerResult(
                task_id=task_id,
                role="sub_orchestrator",
                worker_id=worker_id,
                goal=goal,
                status="failed",
                summary=f"子编排器异常：{type(exc).__name__}: {exc}",
                error=str(exc),
                attempt=attempt,
                queue_wait_ms=queue_wait_ms,
                depth=self.depth + 1,
            )
        artifact = dict(sub.artifact or {})
        handoff = dict(artifact.get("handoff") or {})
        files = [
            str(path)
            for task_entry in (handoff.get("tasks") or [])
            if isinstance(task_entry, dict)
            for path in (task_entry.get("files") or [])
            if str(path).strip()
        ]
        cost = dict(sub.actual_cost or {})
        return WorkerResult(
            task_id=task_id,
            role="sub_orchestrator",
            worker_id=worker_id,
            goal=goal,
            status=sub.status,
            summary=str(
                artifact.get("summary")
                or sub.fault_reason
                or sub.status
            ),
            files=files[:20],
            findings=(
                [str(sub.fault_reason)] if sub.fault_reason else []
            ),
            input_tokens=int(cost.get("input_tokens") or 0),
            output_tokens=int(cost.get("output_tokens") or 0),
            duration_ms=int(cost.get("wall_ms") or 0),
            attempt=attempt,
            queue_wait_ms=queue_wait_ms,
            depth=self.depth + 1,
            artifact_id=sub.local_ckpt_digest,
            error=sub.fault_reason,
            sub_result=sub.model_dump(),
            sub_signals=[
                dict(item)
                for item in (artifact.get("signals") or [])
                if isinstance(item, dict)
            ],
            parent_sub_id=task_id,
            fanout_index=int(task.get("fanout_index", 0) or 0),
            sub_spawn_mode=str(task.get("sub_spawn_mode") or "static"),
            sub_budget_used=int(cost.get("tokens") or 0),
        )

    async def abandon_inflight(
        self, *, reason: str, timed_out: bool
    ) -> None:
        """取消所有在飞任务并补记一条 cancelled/failed 结果。

        用于取消或 deadline 收尾：先 cancel 再 gather，随后逐个释放预算、
        写结果与状态，并只为真正启动过的 worker 补 worker_finished 事件。
        """
        for future in list(self.in_flight.values()):
            future.cancel()
        if self.in_flight:
            await asyncio.gather(
                *self.in_flight.values(), return_exceptions=True
            )
        for task_id in list(self.in_flight):
            self.budget.release(task_id)
            self.task_budget.pop(task_id, None)
            task = self.by_id.get(task_id, {})
            result = WorkerResult(
                task_id=task_id,
                role=str(task.get("role", "explore")),
                worker_id=f"{task.get('role', 'explore')}:{task_id}",
                goal=str(task.get("goal", "")),
                status="cancelled" if not timed_out else "failed",
                summary=reason,
                timed_out=timed_out,
            )
            result.attempt = self.attempts.get(task_id, 1)
            record = result.model_dump()
            self.results.append(record)
            self.status[task_id] = str(record["status"])
            key = f"{result.worker_id}:{result.attempt}"
            if key in self.started_keys:
                self.emit(
                    {"type": "worker_finished", "result": record}
                )
        self.in_flight.clear()

    def finalize(self, record: dict[str, Any]) -> None:
        """记录一条终态结果：发事件、决定重试或落状态、传播阻塞。

        失败且未超重试额度时把任务退回 pending 并写入重试上下文；否则按
        结果状态落定。限流器给出冷却时顺带阻塞全局并发电。`mark_blocked`
        把依赖失败/阻塞的下游标 blocked。
        """
        task_id = str(record.get("task_id", ""))
        finished_at = record.pop("finished_at", None)
        if (
            finished_at is not None
            and record.get("role") == "implement"
            and record.get("merged")
        ):
            record["merge_wait_ms"] = max(
                0,
                int(
                    (time.monotonic() - float(finished_at)) * 1000
                ),
            )
        self.emit({"type": "worker_finished", "result": record})
        attempt = int(record.get("attempt", 1))
        if (
            record.get("status") == "failed"
            and attempt <= self.settings.orchestrator_task_retries
            and is_retryable(record)
        ):
            self.status[task_id] = "pending"
            task = self.by_id.get(task_id)
            if task is not None:
                task["retry_context"] = retry_context(record)
        else:
            self.status[task_id] = str(
                record.get("status", "failed")
            )

        delay = self.rate_limit.on_result(record)
        if delay is not None:
            GLOBAL_LIMITER.block_all(delay)
            self.emit(
                {
                    "type": "worker_throttled",
                    "task_id": task_id,
                    "delay_s": delay,
                    "current_limit": self.rate_limit.current_limit,
                }
            )

        self.consume_proposals(record)
        self.seen = len(self.results)
        before = dict(self.status)
        self.status.update(mark_blocked(self.tasks, self.status))
        for task_id, value in self.status.items():
            if value == "blocked" and before.get(task_id) != "blocked":
                self.emit_blocked(task_id, "依赖任务失败或被阻塞")
