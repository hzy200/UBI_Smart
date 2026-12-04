"""预算与阶段统计：从 `scheduler_run.py` 拆出的 SchedulerBudgetMixin。

纯职责归类，方法体未改动；运行态仍由 `SchedulerRun.__init__` 持有。
"""

from __future__ import annotations

from typing import Any

from ubismart.orchestrator.scheduling import (
    ewma_usage,
    task_token_reserve,
)
from ubismart.platform.observability import inc

# 低于该额度不再启动新任务：把任务"缩"到几百 token 只会让它注定失败，
# 还会让预算耗尽判定失效。
_MIN_TASK_TOKENS = 1_000


class SchedulerBudgetMixin:
    """四维预算（steps/tool_calls/tokens/wall_ms）与阶段统计。

    运行态（`budget` / `budget_guard` / `results` 等）由
    `SchedulerRun.__init__` 持有；这里只放口径集中的判定与告警。
    """

    def budget_status(self):
        """按已结算的 tokens 刷新四维快照并返回状态。"""
        self.budget_guard.refresh_tokens(
            spent=self.budget.spent, reserved=self.budget.reserved
        )
        return self.budget_guard.check()

    def _emit_budget_alerts(self, status) -> None:
        """把 70% 预警 / 100% 耗尽各维度的告警与指标去重后发出。

        以 `(level, dimension)` 为幂等键，同一维度只报一次，避免每个边界
        重复刷屏。
        """
        snapshot = status.snapshot
        ratios = snapshot.ratios()
        used_by_dimension = {
            "steps": snapshot.steps,
            "tool_calls": snapshot.tool_calls,
            "tokens": snapshot.tokens,
            "wall_ms": snapshot.wall_ms,
        }
        limit_by_dimension = {
            "steps": snapshot.step_limit,
            "tool_calls": snapshot.tool_call_limit,
            "tokens": snapshot.token_limit,
            "wall_ms": snapshot.wall_limit_ms,
        }
        for level, dimensions, counter in (
            ("warning", status.warning, "agent_budget_warnings_total"),
            ("exhausted", status.exhausted, "agent_budget_exhausted_total"),
        ):
            for dimension in dimensions:
                key = f"{level}:{dimension}"
                if key in self.budget_warning_emitted:
                    continue
                self.budget_warning_emitted.add(key)
                inc(counter, {"dimension": dimension})
                ratio = ratios.get(dimension, 0.0)
                self.emit(
                    {
                        "type": "budget_warning",
                        "level": level,
                        "dimension": dimension,
                        "used": int(used_by_dimension.get(dimension, 0)),
                        "limit": int(limit_by_dimension.get(dimension, 0)),
                        "ratio": round(ratio, 4),
                        "message": (
                            f"{dimension} 预算已耗尽，停止派发"
                            if level == "exhausted"
                            else f"{dimension} 预算已用 {ratio:.0%}"
                        ),
                    }
                )

    def _record_budget_abort(self, reason: str) -> None:
        """生成 `budget_abort` 报告：已完成任务、被阻塞任务与触发原因。"""
        completed = [
            str(task["id"])
            for task in self.tasks
            if self.status.get(str(task["id"])) in {"success", "partial"}
        ]
        blocked = [
            str(task["id"])
            for task in self.tasks
            if self.status.get(str(task["id"])) in {"blocked", "pending"}
        ]
        self.budget_abort = self.budget_guard.abort_report(
            completed_tasks=completed,
            blocked_tasks=blocked,
        )
        self.budget_abort["reason"] = reason

    def _stop_for_budget(self, status) -> None:
        """预算耗尽：停派发、标阻塞、按维度取消只读在飞任务。

        implement 不在这里取消——其补丁已可能生成，跑完仍照常合并。
        """
        self.stop = True
        self.token_budget_exhausted = (
            self.token_budget_exhausted or "tokens" in status.exhausted
        )
        if "tokens" in status.exhausted:
            self._cancel_readonly_inflight()
        self._block_pending("四维预算耗尽，未派发")
        self._record_budget_abort(
            "预算耗尽：" + "、".join(status.exhausted or ["unknown"])
        )

    def check_budget(self) -> Any:
        """刷新预算、发告警；首次耗尽时进入停止派发流程并返回状态。"""
        status = self.budget_status()
        self._emit_budget_alerts(status)
        if status.exhausted and not self.stop:
            self._stop_for_budget(status)
        return status

    def _stages(self) -> list[int]:
        """任务图里出现过的 stage（非负 int），升序去重。"""
        stages: set[int] = set()
        for task in self.tasks:
            try:
                stages.add(max(0, int(task.get("stage", 0) or 0)))
            except (TypeError, ValueError):
                stages.add(0)
        return sorted(stages)

    def _stage_tasks(self, stage: int) -> list[dict[str, Any]]:
        """属于指定 stage 的任务；非法 stage 归到 0。"""
        tasks: list[dict[str, Any]] = []
        for task in self.tasks:
            try:
                value = max(0, int(task.get("stage", 0) or 0))
            except (TypeError, ValueError):
                value = 0
            if value == stage:
                tasks.append(task)
        return tasks

    def _stage_spent(self, stage: int) -> int:
        """该 stage 已结算的 token 总量（input+output），用于阶段预算判定。"""
        spent = 0
        for result in self.results:
            task = self.by_id.get(str(result.get("task_id", ""))) or {}
            try:
                value = max(0, int(task.get("stage", 0) or 0))
            except (TypeError, ValueError):
                value = 0
            if value != stage:
                continue
            spent += int(result.get("input_tokens") or 0) + int(
                result.get("output_tokens") or 0
            )
        return spent

    def _artifact_refs(self) -> list[dict[str, Any]]:
        """控制检查点引用的产物清单：只存 task_id/attempt/artifact_id。"""
        refs: list[dict[str, Any]] = []
        for result in self.results:
            artifact_id = str(result.get("artifact_id") or "")
            if not artifact_id:
                continue
            refs.append(
                {
                    "task_id": str(result.get("task_id", "")),
                    "attempt": int(result.get("attempt", 1) or 1),
                    "artifact_id": artifact_id,
                }
            )
        return refs

    def estimate_tokens(self, task: dict[str, Any]) -> int:
        """估算任务的 token 预留。

        优先级：任务显式 `max_tokens`（夹到父剩余额度）→ 同角色 EWMA 历史
        ×1.2 → 角色默认预留。结果至少 500，上限 16000；剩余额度低于最小
        可执行切片时不再硬缩，让预算耗尽判定正常触发。
        """
        explicit = task.get("max_tokens")
        if explicit is not None:
            try:
                value = int(explicit)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                # 模型给的上限不能大于父预算剩余额度；否则一个夸张的
                # max_tokens 会让任务在准入阶段看起来永远放不进去。
                # 剩余额度低于最小可执行切片时不要"硬缩"到 1 token 挤进去，
                # 否则预算耗尽判定永远不会触发。
                remaining = self.budget_guard.remaining_tokens()
                if remaining is not None and remaining >= _MIN_TASK_TOKENS:
                    return max(_MIN_TASK_TOKENS, min(value, remaining))
                return value
        observed = ewma_usage(self.results, str(task.get("role", "")))
        if observed > 0:
            estimate = int(observed * 1.2)
        else:
            estimate = task_token_reserve(task)
        return max(500, min(estimate, 16_000))

    def is_document_boundary(self, record: dict[str, Any]) -> bool:
        """每个 document 任务完成都触发一次 steering/checkpoint 边界。"""
        return (
            bool(
                getattr(
                    self.settings,
                    "orchestrator_document_checkpoint",
                    True,
                )
            )
            and str(record.get("role", "")) == "document"
            and str(record.get("status", ""))
            in {"success", "partial"}
        )

    def role_limit(self, role: str) -> int:
        """角色级并发上限；0 表示不限制。author 固定单实例。"""
        # author 是报告写入的全局单实例，不允许配置放大。
        if role == "author":
            return 1
        return {
            "document": int(
                getattr(
                    self.settings,
                    "orchestrator_document_concurrency",
                    2,
                )
            ),
            "vision": int(
                getattr(self.settings, "orchestrator_vision_concurrency", 2)
            ),
        }.get(role, 0)

    def role_token_limit(self, role: str) -> int:
        """角色级 token 总预算；0 表示该角色不单独设上限。"""
        return int(
            {
                "document": getattr(
                    self.settings, "orchestrator_document_token_budget", 0
                ),
                "vision": getattr(
                    self.settings, "orchestrator_vision_token_budget", 0
                ),
                "author": getattr(
                    self.settings, "orchestrator_author_token_budget", 0
                ),
            }.get(role, 0)
        )

    def role_token_spent(self, role: str) -> int:
        """该角色已结算的 token 总量（input+output）。"""
        return sum(
            int(result.get("input_tokens") or 0)
            + int(result.get("output_tokens") or 0)
            for result in self.results
            if str(result.get("role", "")) == role
        )

    def role_budget_exhausted(self, task: dict[str, Any]) -> bool:
        """任务所属角色的 token 总预算是否已用完。"""
        role = str(task.get("role", ""))
        limit = self.role_token_limit(role)
        return limit > 0 and self.role_token_spent(role) >= limit

    def role_available(self, task: dict[str, Any]) -> bool:
        """角色级并发：document/vision/author 各有独立上限。"""
        role = str(task.get("role", ""))
        limit = self.role_limit(role)
        if limit <= 0:
            return True
        active = sum(
            1
            for task_id in self.in_flight
            if str(self.by_id.get(task_id, {}).get("role", "")) == role
        )
        return active < limit

    def hard_timeout(self, role: str) -> float:
        """worker 外层兜底超时；0/None 表示不设（仍受 run deadline 约束）。

        runner 各自有内部超时，但任何一个漏配或卡在同步调用上，都只能等
        整个 run 的 deadline。外层再加一道，确保单任务不会无限占着槽位。
        """
        configured = float(
            getattr(self.settings, "orchestrator_worker_hard_timeout_s", 0.0)
            or 0.0
        )
        if configured > 0:
            return configured
        if role == "implement":
            base = float(self.settings.orchestrator_worker_timeout or 0)
        elif role in {"explore", "review"}:
            base = float(self.settings.explore_timeout or 0)
        else:
            base = max(
                600.0,
                float(self.settings.orchestrator_worker_timeout or 0),
            )
        timeout = max(base, 1.0) + 30.0
        watchdog_ms = int(self.gate.get("watchdog_ms") or 0)
        if watchdog_ms > 0:
            # 预估卡的 watchdog 是 P90 单步墙钟；外层兜底不能比它更宽松。
            timeout = min(timeout, max(1.0, watchdog_ms / 1000.0))
        return timeout

    def gate_timeout(self) -> float:
        """波次 gate 验证的墙钟上限；0 表示按 verify_timeout 推导。"""
        configured = float(
            getattr(self.settings, "orchestrator_gate_timeout_s", 0.0) or 0.0
        )
        if configured > 0:
            return configured
        verify = float(getattr(self.settings, "verify_timeout", 0) or 0)
        return max(1.0, verify * 2 + 30.0)

    def review_timeout(self) -> float:
        """单次补丁审查的墙钟上限；0 表示沿用 review 角色的 hard timeout。"""
        configured = float(
            getattr(
                self.settings,
                "orchestrator_patch_review_timeout_s",
                0.0,
            )
            or 0.0
        )
        if configured > 0:
            return configured
        return self.hard_timeout("review")
