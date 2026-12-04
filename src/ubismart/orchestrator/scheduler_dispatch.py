"""就绪队列、派发与完成结算：从 `scheduler_run.py` 拆出的 SchedulerDispatchMixin。

纯职责归类，方法体未改动；运行态仍由 `SchedulerRun.__init__` 持有。
"""

from __future__ import annotations

import asyncio
import heapq
import time
from typing import Any

from ubismart.orchestrator.contracts import WorkerResult
from ubismart.orchestrator.estimator import (
    sample_from_result,
)
from ubismart.orchestrator.scheduler_plan import (
    deps_met,
    fallback_result,
)
from ubismart.orchestrator.scheduling import (
    aged_priority,
    task_priority,
)
from ubismart.platform.blocking import run_blocking


class SchedulerDispatchMixin:
    """就绪队列、派发与完成结算。

    ready 是最小堆（按优先级取负、入堆序号做稳定序）；完成即解锁依赖，
    不等整批。`in_flight` 记录在飞任务，`queued`/`ready_at` 负责老化。
    """

    def stage_ready(self, task: dict[str, Any]) -> bool:
        """写任务必须等更低 stage 收敛；document_pipeline 保留全角色 barrier。

        普通编排里，stage barrier 只保证写 worker 基于已合并的基线启动；
        explore/review/test 是否能看到前一波改动由显式 `depends_on` 决定，
        提前跑能减少波次之间的尾部空转。document_pipeline 是例外：它的
        summary/review 依赖 stage 表达“先抽取、后归并”，没有依赖时也必须等。
        """
        try:
            stage = int(task.get("stage", 0) or 0)
        except (TypeError, ValueError):
            stage = 0
        if stage <= 0:
            return True
        state = getattr(self, "state", {}) or {}
        document_pipeline = (
            str(state.get("workflow") or "") == "document_pipeline"
        )
        role = str(task.get("role", ""))
        if role != "implement" and not document_pipeline:
            return True
        for other in self.tasks:
            other_id = str(other.get("id", ""))
            if other_id == str(task.get("id", "")):
                continue
            try:
                other_stage = int(other.get("stage", 0) or 0)
            except (TypeError, ValueError):
                other_stage = 0
            if other_stage >= stage:
                continue
            if (
                not document_pipeline
                and str(other.get("role", "")) != "implement"
            ):
                continue
            if (
                other_id in self.in_flight
                or self.status.get(other_id) == "pending"
            ):
                return False
        if not document_pipeline:
            # 前一波的 gate 还没跑完时，后一波 implement 不能启动。
            for gate_stage in self.gate_tasks:
                if gate_stage < stage:
                    return False
        return True

    def dependency_context(self, task: dict[str, Any]) -> dict[str, Any]:
        """汇总本任务依赖的最新结果（每依赖取 attempt 最大那条）。

        只裁剪出可回灌的摘要/发现/文件/来源，避免把整段 worker 上下文塞进
        子任务提示；缺失结果依赖直接跳过。
        """
        latest: dict[str, dict[str, Any]] = {}
        for result in self.results:
            task_id = str(result.get("task_id", ""))
            previous = latest.get(task_id)
            if previous is None or int(result.get("attempt", 1)) >= int(
                previous.get("attempt", 1)
            ):
                latest[task_id] = result
        entries: list[dict[str, Any]] = []
        for dep in task.get("depends_on") or []:
            result = latest.get(str(dep))
            if not result:
                continue
            entries.append(
                {
                    "task_id": str(dep),
                    "role": str(result.get("role", "")),
                    "status": str(result.get("status", "")),
                    "summary": str(result.get("summary", ""))[:1_500],
                    "findings": [
                        str(item)
                        for item in (result.get("findings") or [])[:8]
                    ],
                    "files": [
                        str(item)
                        for item in (result.get("files") or [])[:20]
                    ],
                    "sources": [
                        dict(item)
                        for item in (result.get("sources") or [])[:50]
                        if isinstance(item, dict)
                    ],
                }
            )
        return {"tasks": entries}

    def refresh_ready(self) -> None:
        """把依赖已满足、stage 已放行且未入队的 pending 任务压入 ready 堆。

        幂等：已 queued / in_flight / 非 pending 的任务不会重复入堆。
        """
        for task in self.tasks:
            task_id = str(task["id"])
            if self.status.get(task_id, "pending") != "pending":
                continue
            if task_id in self.in_flight or task_id in self.queued:
                continue
            if not deps_met(task, self.status):
                continue
            if not self.stage_ready(task):
                continue
            now = time.monotonic()
            self.ready_at.setdefault(task_id, now)
            heapq.heappush(
                self.ready, (-task_priority(task), self.seq, task_id)
            )
            self.seq += 1
            self.queued.add(task_id)

    def age_ready(self, now: float) -> None:
        """按等待时长重算 ready 任务的优先级并重建堆，防止长任务饿死。"""
        if not self.ready:
            return
        rebuilt: list[tuple[int, int, str]] = []
        for _neg, order, task_id in self.ready:
            task = self.by_id.get(task_id)
            if task is None:
                continue
            waited = now - self.ready_at.get(task_id, now)
            rebuilt.append(
                (
                    -aged_priority(task_priority(task), waited),
                    order,
                    task_id,
                )
            )
        self.ready[:] = rebuilt
        heapq.heapify(self.ready)

    def _ready_is_stale(self, task_id: str) -> bool:
        """堆里这条是否已失效：任务已被派发/改状态，可安全丢弃。"""
        return (
            self.status.get(task_id, "pending") != "pending"
            or task_id in self.in_flight
        )

    def _forget_ready(self, task_id: str) -> None:
        """清理 ready 辅助状态（queued / ready_at），任务不再算“就绪中”。"""
        self.queued.discard(task_id)
        self.ready_at.pop(task_id, None)

    def _block_role_budget(self, task: dict[str, Any]) -> None:
        """角色 token 预算耗尽：把该任务标 blocked 并发出事件。"""
        task_id = str(task["id"])
        role = str(task.get("role", ""))
        self.status[task_id] = "blocked"
        task["blocked_reason"] = f"{role} 角色 token 预算已耗尽"
        self.emit_blocked(task_id, str(task["blocked_reason"]))
        self._forget_ready(task_id)

    def _scan_ready(
        self,
    ) -> tuple[
        tuple[tuple[int, int, str], dict[str, Any], int] | None,
        list[tuple[int, int, str]],
        bool,
        bool,
    ]:
        """从 ready 堆里挑一个可立即派发的任务。

        返回 `(chosen, deferred, stage_deferred, budget_blocked)`：`chosen`
        是 `(堆项, 任务, 预留)` 或 None；`deferred` 是暂时放不进去、需回堆
        的项；后两个布尔标记“是否因 stage gate / 预算而未选中”，供上层区分
        “暂时等待”与“真的没救”。角色预算耗尽的任务直接标 blocked。
        """
        self.budget_guard.refresh_tokens(
            spent=self.budget.spent, reserved=self.budget.reserved
        )
        chosen: (
            tuple[tuple[int, int, str], dict[str, Any], int] | None
        ) = None
        deferred: list[tuple[int, int, str]] = []
        stage_deferred = False
        budget_blocked = False
        while self.ready:
            entry = heapq.heappop(self.ready)
            task_id = entry[2]
            if self._ready_is_stale(task_id):
                self._forget_ready(task_id)
                continue
            task = self.by_id.get(task_id)
            if task is None:
                self._forget_ready(task_id)
                continue
            if not self.stage_ready(task):
                stage_deferred = True
                deferred.append(entry)
                continue
            if self.role_budget_exhausted(task):
                self._block_role_budget(task)
                continue
            if not self.role_available(task):
                deferred.append(entry)
                continue
            if (
                str(task.get("role", "")) == "implement"
                and self.implement_backpressure()
            ):
                deferred.append(entry)
                continue
            reserve = self.estimate_tokens(task)
            if self.budget.can_reserve(reserve):
                self._forget_ready(task_id)
                chosen = (entry, task, reserve)
                break
            budget_blocked = True
            deferred.append(entry)
        return chosen, deferred, stage_deferred, budget_blocked

    def _budget_really_exhausted(self) -> bool:
        """预算是否真的无法再启动任何 ready 任务。

        真的耗尽 = 即便释放所有只读预留也放不下任何 ready 任务（无在飞或
        最小预留都超过可用额度）。否则先等在飞任务结算（实际用量常低于
        预留），避免过早止损。
        """
        reserves = [
            self.estimate_tokens(self.by_id[task_id])
            for _entry, _order, task_id in self.ready
            if task_id in self.by_id
        ]
        min_reserve = min(reserves) if reserves else 0
        available = (
            max(0, self.budget.limit - self.budget.spent)
            if self.budget.enabled
            else 0
        )
        return not self.in_flight or min_reserve > available

    def _handle_no_candidate(
        self, *, stage_deferred: bool, budget_blocked: bool
    ) -> None:
        """没有可派发任务时的收尾判断。

        只有确定“再也放不下”才止损：预算真耗尽时停派发、取消只读在飞；
        若仍有在飞/背压/stage 等待，则本轮挂起等待下一次完成再试。
        """
        if budget_blocked and self._budget_really_exhausted():
            self.token_budget_exhausted = True
            # 停派发；只读在飞取消，implement 跑完并照常合并。
            self.stop = True
            self._cancel_readonly_inflight()
            self._block_pending("token 预算耗尽，未派发")
            self._record_budget_abort("token 预算不足以启动剩余任务")
            return
        if (
            self.in_flight
            or self.implement_backpressure()
            or stage_deferred
        ):
            return
        if self.budget.enabled:
            self.token_budget_exhausted = True
        self._block_pending("token 预算不足以启动任何剩余任务")
        if self.budget.enabled:
            self._record_budget_abort("token 预算不足以启动任何剩余任务")

    async def _refresh_worktree_base(
        self, paths: set[str]
    ) -> bool:
        """用上一个 base commit + 新合并路径增量生成临时基线。

        只扫描本次合并的路径，避免每波都重新 `git add -A` 全仓。
        失败返回 False，调用方清空 base 并回退全量生成。
        """
        if (
            self.sandbox is None
            or not self.root
            or not self.worktree_base
        ):
            return False
        from ubismart.orchestrator.implement import (
            _create_seed_commit,
            stage_args,
        )

        error, _unused, commit, _files, _bytes = await run_blocking(
            _create_seed_commit,
            self.sandbox,
            self.root,
            stage_args(),
            self.settings,
            base_ref=self.worktree_base,
            paths=sorted(paths),
        )
        if error or not commit:
            return False
        self.worktree_base = commit
        return True

    async def _ensure_worktree_base(self) -> tuple[bool, str]:
        """生成（或复用）本 run 的临时 base commit。

        只在本 run 已合并过补丁时需要；多个 worker 并发到达时由锁保证
        只生成一次。合并后 `flush_merges` 会清空并在下一批重新生成。
        """
        if self.worktree_base:
            return True, ""
        if not self.merged_paths or self.sandbox is None or not self.root:
            return True, ""
        async with self._base_lock:
            if self.worktree_base:
                return True, ""
            from ubismart.orchestrator.implement import (
                _create_seed_commit,
                stage_args,
            )

            error, _unused, commit, _files, _bytes = await run_blocking(
                _create_seed_commit,
                self.sandbox,
                self.root,
                stage_args(),
                self.settings,
            )
            if error or not commit:
                return False, error or "无法生成临时基线"
            self.worktree_base = commit
            return True, ""

    def _launch_candidate(
        self,
        chosen: tuple[tuple[int, int, str], dict[str, Any], int],
    ) -> None:
        """预留 token、登记尝试并 `create_task` 启动 worker。

        预留失败（并发竞争）时把堆项放回 ready，不丢任务；启动成功后把
        future 同时登记进 `in_flight` 与 `future_task`，供完成结算反查。
        """
        entry, task, reserve = chosen
        task_id = str(task["id"])
        if not self.budget.reserve(task_id, reserve):
            heapq.heappush(self.ready, entry)
            self.queued.add(task_id)
            return
        # 预留是硬切片的兜底值；run_one 会优先用任务显式预算或角色总预算。
        self.task_budget[task_id] = reserve if self.budget.enabled else 0
        self.attempts[task_id] = self.attempts.get(task_id, 0) + 1
        self.queued_at[task_id] = time.monotonic()
        future = asyncio.create_task(self.run_one(task))
        self.in_flight[task_id] = future
        self.future_task[future] = task_id

    def dispatch_ready(self, now: float) -> None:
        """在并发上限与限流允许的前提下，尽可能多地启动 ready 任务。

        每轮先扫描再启动，直到无候选、触顶或 stop；`_scan_ready` 未选中的
        deferred 项会被放回堆，避免丢失。
        """
        while (
            self.ready
            and not self.stop
            and len(self.in_flight) < self.rate_limit.current_limit
            and self.rate_limit.can_launch(now)
        ):
            chosen, deferred, stage_deferred, budget_blocked = (
                self._scan_ready()
            )
            for entry in deferred:
                heapq.heappush(self.ready, entry)

            if chosen is None:
                self._handle_no_candidate(
                    stage_deferred=stage_deferred,
                    budget_blocked=budget_blocked,
                )
                return

            self._launch_candidate(chosen)

    async def drain_completed(
        self, done: set[asyncio.Task[WorkerResult]]
    ) -> None:
        """结算已完成 future：记账、判定终态、进入合并或 finalize。

        implement 成功/部分成功时立即置 `merging` 并离开 pending（否则会被
        `refresh_ready` 重新派发，出过 P0）；在取消态下则直接取消不合并。
        每个结果按需触发边界检查（steering / 文档完成点）。
        """
        for future in done:
            task_id = self.future_task.pop(future)
            self.in_flight.pop(task_id, None)
            try:
                result = future.result()
            except asyncio.CancelledError:
                result = fallback_result(
                    self.by_id,
                    task_id,
                    "cancelled",
                    "调度器取消或 deadline 到期",
                    timed_out=True,
                )
            except Exception as exc:  # noqa: BLE001
                result = fallback_result(
                    self.by_id,
                    task_id,
                    "failed",
                    f"worker 异常：{type(exc).__name__}: {exc}",
                    error=str(exc),
                )
            result.attempt = self.attempts.get(task_id, 1)
            record = result.model_dump()
            # 仅实现任务需要算"完成 → 合并"的等待；finalize 负责消费并移除。
            record["finished_at"] = time.monotonic()
            self.budget.settle(task_id, record)
            self.budget_guard.consume(record)
            self.detect_repeat_actions(record)
            self.task_budget.pop(task_id, None)
            if record.get("status") in {"success", "partial"}:
                await run_blocking(
                    self.estimation_store.record,
                    sample_from_result(
                        record,
                        task_type=self.estimation_task_type,
                        model=self.role_models.get(
                            str(record.get("role", "")),
                            self.estimation_model,
                        ),
                    ),
                )
            if self.cancelled() and record.get("role") == "implement":
                if record.get("status") in {"success", "partial"}:
                    record["status"] = "cancelled"
                    record["merged"] = False
                    record["merge_error"] = "用户取消，未合并"
            self.results.append(record)

            if (
                record.get("role") == "implement"
                and self.sandbox is not None
                and self.root
                and not self.cancelled()
                and record.get("status")
                not in {"cancelled", "failed"}
            ):
                self.status[str(record.get("task_id", ""))] = (
                    "merging"
                )
                # 重试可能换了补丁路径；旧缓存不能用于新记录。
                self.merge_paths.pop(
                    str(record.get("task_id", "")), None
                )
                self.merge_queue.add(record)
            else:
                self.finalize(record)
            await self._journal_completed(record)
            self.completed_since_boundary += 1
            document_boundary = self.is_document_boundary(record)
            if (
                document_boundary
                or self.completed_since_boundary
                >= self.checkpoint_every
            ):
                await self._check_boundary(
                    document_boundary=document_boundary
                )

    async def _steering_pending(self) -> bool:
        """是否有待消费的用户指令。

        `peek` 会 stat/读取 steering 文件，属于宿主 IO，放到线程池里。
        读取失败按“没有指令”处理：不能让一次磁盘抖动停掉整轮调度。
        """
        if self.steering is None or not self.thread_id:
            return False
        try:
            return bool(
                await run_blocking(
                    self.steering.peek, self.thread_id
                )
            )
        except Exception:  # noqa: BLE001 - steering 读取失败不阻断调度
            return False

    async def _check_boundary(self, *, document_boundary: bool) -> None:
        """完成数到达边界。

        边界不再停掉派发：worker 结果已经逐条写入 journal、事件也已发出，
        继续补位能把宽 DAG 的尾部空转消掉。只有确实有待消费的用户指令
        （pause/cancel/add/replan/...）时才回到 steering_dispatch，由它
        负责 drain 后的语义与 interrupt。
        """
        self.completed_since_boundary = 0
        await self._save_progress()
        if await self._steering_pending():
            self.stop = True
