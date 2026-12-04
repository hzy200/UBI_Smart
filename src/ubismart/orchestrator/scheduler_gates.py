"""阶段门、波次门与进度检查点：从 `scheduler_run.py` 拆出的 SchedulerGatesMixin。

纯职责归类，方法体未改动；运行态仍由 `SchedulerRun.__init__` 持有。
"""

from __future__ import annotations

import asyncio
from typing import Any

from ubismart.platform.blocking import run_blocking
from ubismart.session.worker_journal import (
    request_fingerprint,
)


def _progress_result(record: dict[str, Any]) -> dict[str, Any]:
    """裁剪一条 worker 结果，供软检查点恢复；大字段（tool_calls/matrix）丢弃。"""
    keys = (
        "task_id",
        "role",
        "worker_id",
        "goal",
        "status",
        "summary",
        "files",
        "findings",
        "verification",
        "citations",
        "sources",
        "coverage",
        "output_format",
        "output_path",
        "patch_path",
        "merged",
        "merge_error",
        "snapshot_ids",
        "attempt",
        "timed_out",
        "scope_violations",
        "input_tokens",
        "output_tokens",
        "duration_ms",
    )
    result = {key: record[key] for key in keys if key in record}
    sources = record.get("sources") or []
    if sources:
        result["sources"] = [
            dict(item) for item in sources[:20] if isinstance(item, dict)
        ]
    result["tool_calls"] = []
    return result


class SchedulerGatesMixin:
    """阶段门、波次门与进度检查点。

    阶段门按 stage 收敛后写控制检查点；波次门在后台 task 里跑受影响测试，
    只阻塞下一波 implement。控制检查点只存契约/任务/产物引用/预算/早停，
    不存全量消息（与 LangGraph 恢复 checkpoint 分开）。
    """

    async def _save_control_checkpoint(
        self,
        *,
        stage: int,
        status: str,
        reason: str,
        completed: int,
        failed: int,
    ) -> str:
        """写一个只含引用与统计的轻量控制检查点，返回检查点 id。

        失败/预算耗尽的阶段也照样落盘：前序产物保留，后续阶段才停。保留最近
        20 条引用，避免状态无限膨胀。
        """
        plan_version = int(self.state.get("plan_version", 0) or 0)
        checkpoint_id = (
            f"stage-{stage}-v{plan_version}-{len(self.results)}"
        )
        payload = {
            "checkpoint_id": checkpoint_id,
            "thread_id": self.thread_id,
            "stage": stage,
            "status": status,
            "reason": reason,
            "plan_version": plan_version,
            "contract": dict(self.state.get("contract") or {}),
            "tasks": self.tasks,
            "task_status": self.status,
            "artifact_refs": self._artifact_refs(),
            "budget": self.budget_guard.snapshot().as_dict(),
            "early_stop": {
                "token_budget_exhausted": self.token_budget_exhausted,
                "budget_abort": self.budget_abort,
                "same_failure_count": int(
                    self.state.get("same_failure_count", 0) or 0
                ),
            },
            "wave_gates": self.wave_gates,
            "completed": completed,
            "failed": failed,
        }
        saved = await run_blocking(self.control_store.save, payload)
        if saved:
            self.control_checkpoints = (
                self.control_checkpoints
                + [
                    {
                        "checkpoint_id": saved,
                        "stage": stage,
                        "status": status,
                        "plan_version": plan_version,
                    }
                ]
            )[-20:]
        return saved

    async def _check_phase_gates(self) -> bool:
        """阶段门：阶段完成→控制检查点/中间交付；失败→只回退本阶段之后。"""
        if not self.phase_gates or self.interface_first:
            return True
        for stage in self._stages():
            if stage in self.phase_gate_done:
                continue
            tasks = self._stage_tasks(stage)
            if not tasks:
                continue
            statuses = [
                str(self.status.get(str(task["id"]), "pending"))
                for task in tasks
            ]
            if any(
                value in {"pending", "merging"} for value in statuses
            ) or any(str(task["id"]) in self.in_flight for task in tasks):
                continue
            completed = sum(
                1 for value in statuses if value in {"success", "partial"}
            )
            failed = sum(
                1
                for value in statuses
                if value in {"failed", "blocked", "cancelled"}
            )
            reason = ""
            if self.stage_token_limit > 0 and self._stage_spent(
                stage
            ) >= self.stage_token_limit:
                reason = (
                    f"阶段 {stage} 预算耗尽"
                    f"（>{self.stage_token_limit} tokens）"
                )
            elif failed:
                reason = f"阶段 {stage} 有 {failed} 个任务未成功"
            status = "failed" if reason else "passed"
            self.phase_gate_done.add(stage)
            if reason:
                self._record_gate(stage, "failed", reason)
                self._block_after_stage(
                    stage, f"{reason}，已停止后续阶段"
                )
            else:
                self._record_gate(stage, "passed", "")
            checkpoint_id = await self._save_control_checkpoint(
                stage=stage,
                status=status,
                reason=reason,
                completed=completed,
                failed=failed,
            )
            self.emit(
                {
                    "type": "stage_done",
                    "stage": stage,
                    "status": status,
                    "reason": reason,
                    "completed": completed,
                    "failed": failed,
                    "checkpoint_id": checkpoint_id,
                    "plan_version": int(
                        self.state.get("plan_version", 0) or 0
                    ),
                }
            )
            if reason:
                return False
        return True

    def _progress_payload(self) -> dict[str, Any]:
        """软进度快照的载荷：状态/尝试数/裁剪后的结果/已合并路径/基线。"""
        return {
            "checkpoint_id": "progress",
            "kind": "scheduler_progress",
            "thread_id": self.thread_id,
            "request_hash": request_fingerprint(self.request),
            "plan_version": int(
                self.state.get("plan_version", 0) or 0
            ),
            "task_status": dict(self.status),
            "task_attempts": dict(self.attempts),
            "worker_results": [
                _progress_result(record) for record in self.results
            ],
            "merged_paths": sorted(self.merged_paths),
            "worktree_base": self.worktree_base,
        }

    async def _save_progress(self) -> None:
        """边界处落一份轻量进度快照，不返回父图。

        LangGraph 的节点级 checkpoint 只在节点返回时产生；这里补一份
        “已经完成到哪”的证据，进程崩溃后可与 worker journal 一起恢复。
        """
        if not self.control_store.enabled:
            return
        try:
            await run_blocking(
                self.control_store.save, self._progress_payload()
            )
        except Exception:  # noqa: BLE001 - 进度快照失败不阻断调度
            return

    async def _restore_progress(self) -> None:
        """恢复同一 plan_version 下的已完成结果。

        只恢复成功的只读结果与**已合并**的 implement；未合并的补丁
        worktree 已清理，重跑更安全。请求或 plan_version 不匹配时忽略。
        """
        if not self.control_store.enabled:
            return
        # 只有“上一轮异常中断”才恢复；全新 run 即使请求相同也不能复用
        # 旧进度（plan_version 相同的老 checkpoint、测试残留等）。
        if not str(self.state.get("recovery_notice") or "").strip():
            return
        try:
            payload = await run_blocking(
                self.control_store.load, self.thread_id, "progress"
            )
        except Exception:  # noqa: BLE001
            return
        if not isinstance(payload, dict):
            return
        if str(payload.get("kind") or "") != "scheduler_progress":
            return
        if str(payload.get("request_hash") or "") != request_fingerprint(
            self.request
        ):
            return
        if int(payload.get("plan_version", -1) or -1) != int(
            self.state.get("plan_version", 0) or 0
        ):
            return
        existing = {
            str(record.get("task_id", ""))
            for record in self.results
        }
        restored: list[dict[str, Any]] = []
        for raw in payload.get("worker_results") or []:
            if not isinstance(raw, dict):
                continue
            task_id = str(raw.get("task_id") or "")
            task = self.by_id.get(task_id)
            if task is None or task_id in existing:
                continue
            status = str(raw.get("status") or "")
            if status not in {"success", "partial"}:
                continue
            role = str(raw.get("role") or task.get("role") or "")
            if role == "implement" and not bool(raw.get("merged")):
                continue
            record = dict(raw)
            record["reused"] = True
            record["attempt"] = max(
                int(record.get("attempt", 1) or 1),
                int(self.attempts.get(task_id, 1) or 1),
            )
            self.results.append(record)
            self.status[task_id] = status
            self.attempts[task_id] = int(record["attempt"])
            existing.add(task_id)
            restored.append(record)
        if not restored:
            return
        self.reused_records.extend(restored)
        self.seen = len(self.results)
        for path in payload.get("merged_paths") or []:
            text = str(path).strip()
            if text:
                self.merged_paths.add(text)
        base = str(payload.get("worktree_base") or "").strip()
        if base and not self.worktree_base and self.merged_paths:
            self.worktree_base = base

    def _record_gate(
        self, stage: int, status: str, reason: str
    ) -> None:
        """记录/更新某 stage 的波次门结论并发 wave_gate 事件（按 stage 去重）。"""
        self.wave_gates = [
            item
            for item in self.wave_gates
            if int(item.get("stage", 0) or 0) != stage
        ]
        self.wave_gates.append(
            {"stage": stage, "status": status, "reason": reason}
        )
        self.emit(
            {
                "type": "wave_gate",
                "stage": stage,
                "status": status,
                "reason": reason,
            }
        )

    def _block_after_stage(self, stage: int, reason: str) -> None:
        """把 stage 更大的 pending 任务标 blocked，并停止调度。

        前序阶段已完成的产物保留；这里只切断后续阶段。
        """
        for task in self.tasks:
            task_id = str(task["id"])
            try:
                task_stage = int(task.get("stage", 0) or 0)
            except (TypeError, ValueError):
                task_stage = 0
            if task_stage <= stage:
                continue
            if self.status.get(task_id, "pending") != "pending":
                continue
            self.status[task_id] = "blocked"
            task["blocked_reason"] = reason
            self.emit_blocked(task_id, reason)
        self.stop = True

    def _wave_definitions(self) -> tuple[list[dict[str, Any]], int]:
        """返回按 stage 升序的波次定义与最后一波 stage（空时 -1）。"""
        waves = sorted(
            (
                wave
                for wave in self.change_contract.get("waves") or []
                if isinstance(wave, dict)
            ),
            key=lambda item: int(item.get("stage", 0) or 0),
        )
        last_stage = (
            int(waves[-1].get("stage", 0) or 0) if waves else -1
        )
        return waves, last_stage

    def _gate_passed_stages(self) -> set[int]:
        """已放行（passed/skipped）的 stage 集合，避免重复跑 gate。"""
        return {
            int(item.get("stage", 0) or 0)
            for item in self.wave_gates
            if item.get("status") in {"passed", "skipped"}
        }

    async def _schedule_wave_gates(self) -> None:
        """启动可运行的波次 gate，但**不等待**验证完成。

        gate 跑在后台 task 里，只有下一波 implement 会等它；只读任务继续
        由主循环派发，减少波次之间的空转。
        """
        if not self.interface_first:
            return
        waves, last_stage = self._wave_definitions()
        passed = self._gate_passed_stages()
        for wave in waves:
            stage = int(wave.get("stage", 0) or 0)
            if stage in passed or stage in self.gate_tasks:
                continue
            tasks = [
                task
                for task in self.tasks
                if str(task.get("role", "")) == "implement"
                and int(task.get("stage", 0) or 0) == stage
            ]
            if not tasks:
                self._record_gate(stage, "passed", "该波次没有 implement")
                passed.add(stage)
                continue
            statuses = [
                str(self.status.get(str(task["id"]), "pending"))
                for task in tasks
            ]
            if any(
                value in {"failed", "blocked", "cancelled"}
                for value in statuses
            ):
                self._record_gate(stage, "failed", "该波次未成功")
                self._block_after_stage(
                    stage, "上一波次未成功，已停止后续波次"
                )
                return
            if any(value in {"pending", "merging"} for value in statuses):
                return
            # 最后一波由主图完整 verify 兜底，不重复跑。
            if stage == last_stage:
                self._record_gate(
                    stage, "skipped", "最后一波由主图 verify"
                )
                passed.add(stage)
                continue
            tests = [
                str(item) for item in (wave.get("gate_tests") or [])
            ]
            if not tests:
                # 没有受影响测试时不要退化成全量套件。
                self._record_gate(stage, "skipped", "无 gate_tests")
                passed.add(stage)
                continue
            if self.sandbox is None or not self.root:
                self._record_gate(stage, "skipped", "无沙箱，跳过 gate")
                passed.add(stage)
                continue
            task = asyncio.create_task(
                self._run_wave_gate(stage, tuple(tests))
            )
            self.gate_tasks[stage] = task
            self.gate_future_stage[task] = stage
            # 只允许一个 gate 在飞；后续波次必须等它。
            return

    async def _collect_wave_gates(self) -> bool:
        """收取已完成的 gate 结果；返回 False 表示后续波次应停止。"""
        if not self.gate_tasks:
            return True
        for stage, task in list(self.gate_tasks.items()):
            if not task.done():
                continue
            self.gate_tasks.pop(stage, None)
            self.gate_future_stage.pop(task, None)
            try:
                outcome, payload = task.result()
            except asyncio.CancelledError:
                outcome, payload = "cancelled", None
            except Exception as exc:  # noqa: BLE001
                outcome, payload = "error", exc
            if outcome in {"cancelled", "deadline"}:
                reason = (
                    "用户取消"
                    if outcome == "cancelled"
                    else "编排 deadline 到期"
                )
                self._record_gate(
                    stage, "cancelled", f"波次 gate 等待期间{reason}"
                )
                self._block_after_stage(
                    stage,
                    f"波次 {stage} gate 等待期间{reason}，已停止后续波次",
                )
                return False
            if outcome == "timeout":
                self._record_gate(stage, "failed", "波次 gate 验证超时")
                self._block_after_stage(
                    stage, f"波次 {stage} gate 验证超时，已停止后续波次"
                )
                return False
            if outcome == "error":
                gate_status = "error"
            else:
                gate_status = str(getattr(payload, "status", ""))
            if gate_status == "ok" or gate_status in {
                "not_configured",
                "skipped",
            }:
                self._record_gate(
                    stage,
                    "passed",
                    "" if gate_status == "ok" else gate_status,
                )
                continue
            self._record_gate(
                stage, "failed", f"波次 gate 验证 {gate_status}"
            )
            self._block_after_stage(
                stage, f"波次 {stage} gate 未通过，已停止后续波次"
            )
            return False
        return True

    def _abort_wave_gates(self, reason: str) -> None:
        """取消在飞 gate，并把对应波次标记为中止。"""
        for stage, task in list(self.gate_tasks.items()):
            task.cancel()
            self.gate_tasks.pop(stage, None)
            self.gate_future_stage.pop(task, None)
            self._record_gate(
                stage, "cancelled", f"波次 gate 等待期间{reason}"
            )
            self._block_after_stage(
                stage,
                f"波次 {stage} gate 等待期间{reason}，已停止后续波次",
            )
