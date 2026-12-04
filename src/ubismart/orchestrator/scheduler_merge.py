"""补丁审查与合并队列：从 `scheduler_run.py` 拆出的 SchedulerMergeMixin。

纯职责归类，方法体未改动；运行态仍由 `SchedulerRun.__init__` 持有。
"""

from __future__ import annotations

import asyncio
import posixpath
from typing import Any

from ubismart.orchestrator.patch_review import validate_review_issues
from ubismart.platform.blocking import run_blocking


class SchedulerMergeMixin:
    """补丁审查与合并队列的调度侧编排。

    把“谁在飞、能否提前合并、整批还是按分量 flush、取消时如何丢弃”
    收在一处；真正的 git 语义在 `merge.py`。
    """

    def implement_active(self) -> bool:
        """是否仍有 implement 正在运行（只看 in_flight）。"""
        return self.merge_queue.has_active_implement(
            in_flight=set(self.in_flight),
            status=self.status,
            by_id=self.by_id,
        )

    def implement_backpressure(self) -> bool:
        """待合并补丁 + 在飞 implement 是否已达背压上限。

        达到上限时新 implement 暂不派发，避免补丁无限堆积；只读任务不受影响。
        """
        active = sum(
            1
            for task_id in self.in_flight
            if str(self.by_id.get(task_id, {}).get("role", ""))
            == "implement"
        )
        return (
            len(self.merge_queue.pending) + active
            >= self.max_pending_merges
        )

    def _inflight_paths(self) -> set[str]:
        """在飞 implement 的写范围与已知补丁路径。

        写范围可能是目录（`app/`），因此判定用前缀包含，而不是简单集合相交。
        """
        blocked: set[str] = set()
        for task_id in self.in_flight:
            task = self.by_id.get(task_id) or {}
            for scope in task.get("write_scope") or []:
                normalized = str(scope).strip().replace("\\", "/").rstrip("/")
                if normalized:
                    blocked.add(normalized)
            blocked.update(self.merge_paths.get(task_id, []))
        return blocked

    async def _read_patch_text(self, record: dict[str, Any]) -> str:
        """读取补丁文本供审查；越界路径或读失败返回空串（跳过审查）。"""
        if self.sandbox is None or not self.root:
            return ""
        patch_path = str(record.get("patch_path") or "")
        if not patch_path:
            return ""
        relative = posixpath.relpath(patch_path, self.root)
        if relative.startswith(".."):
            return ""
        max_chars = max(
            4_000,
            int(
                getattr(
                    self.settings,
                    "orchestrator_patch_review_max_chars",
                    60_000,
                )
                or 60_000
            ),
        )
        try:
            from ubismart.sandbox.fs import SandboxFs

            return await run_blocking(
                SandboxFs(self.sandbox, self.root).read_text,
                relative,
                max_bytes=max_chars * 4,
            )
        except Exception:  # noqa: BLE001 - 读不到补丁就跳过审查
            return ""

    async def _review_patches(
        self, records: list[dict[str, Any]]
    ) -> list[dict[str, Any]] | None:
        """合并前审查；返回允许合并的记录，拒绝项已 finalize。

        返回 `None` 表示等待审查期间被取消或 deadline 到期：调用方必须
        保留待合并队列，不能把整批记录当成“审查拒绝”丢弃。
        """
        if (
            self.patch_reviewer is None
            or self.sandbox is None
            or not self.root
        ):
            return records
        limit = max(
            1,
            int(
                getattr(
                    self.settings,
                    "orchestrator_patch_review_concurrency",
                    2,
                )
                or 1
            ),
        )
        semaphore = asyncio.Semaphore(limit)
        review_timeout = self.review_timeout()
        read_timeout = min(30.0, review_timeout)
        aborted = {"_abort": True}

        async def decide(
            record: dict[str, Any],
        ) -> tuple[dict[str, Any], dict[str, Any] | None, str]:
            """读取补丁并审查，返回记录、审查结论与补丁文本。"""
            outcome, patch_text = await self._await_with_cancel(
                lambda: self._read_patch_text(record),
                wait_budget_s=read_timeout,
            )
            if outcome in {"cancelled", "deadline"}:
                return record, aborted, ""
            if outcome != "ok" or not patch_text:
                return record, None, ""
            async with semaphore:
                outcome, verdict = await self._await_with_cancel(
                    lambda: self.patch_reviewer(
                        record, patch_text, self.config
                    ),
                    wait_budget_s=review_timeout,
                )
            if outcome in {"cancelled", "deadline"}:
                return record, aborted, patch_text
            # 超时/异常与现有语义一致：审查没给出结论时不阻塞合并。
            if outcome != "ok" or not isinstance(verdict, dict):
                return record, None, patch_text
            return record, verdict, patch_text

        # 审查是 LLM 调用；并发执行避免把合并尾部拉长。finalize 仍在
        # 主协程里顺序执行，避免并发改写共享的 status / 事件。
        outcomes = await asyncio.gather(*(decide(record) for record in records))
        if any(
            isinstance(verdict, dict) and verdict.get("_abort")
            for _, verdict, _ in outcomes
        ):
            return None
        approved: list[dict[str, Any]] = []
        for record, verdict, patch_text in outcomes:
            if verdict is None:
                approved.append(record)
                continue
            # 即使 reviewer 实现没有做校验，这里也再过滤一次：路径/行号对不上
            # 补丁的意见不能触发重跑，否则一次幻觉就是一轮 implement 成本。
            issues, _dropped = validate_review_issues(
                [
                    item
                    for item in (verdict.get("issues") or [])
                    if isinstance(item, dict)
                ],
                record,
                patch_text,
            )
            blocking = [
                item
                for item in issues
                if str(item.get("severity", "")) == "blocking"
            ]
            if not blocking:
                approved.append(record)
                continue
            rendered = [
                (
                    f"[patch-review] {item.get('path', '')}:"
                    f"{int(item.get('line', 0) or 0)} "
                    f"{item.get('message', '')}"
                ).strip()
                for item in issues[:8]
            ]
            record["status"] = "failed"
            record["merged"] = False
            record["merge_error"] = (
                "补丁审查未通过："
                + ("；".join(rendered[:3]) or "存在阻塞问题")
            )
            record["findings"] = [
                *(record.get("findings") or []),
                *rendered,
            ]
            # 交给 finalize：在重试额度内会带 findings 重新派发。
            self.finalize(record)
        return approved

    async def _flush_approved(
        self, records: list[dict[str, Any]]
    ) -> bool | None:
        """审查后把通过项交给合并队列；返回是否有补丁落盘。

        `None` 表示审查期间被取消/deadline：调用方必须保留记录，交由取消
        收尾路径处理，不能当成“全被拒”丢弃。
        """
        approved = await self._review_patches(records)
        if approved is None:
            # 取消/deadline：调用方必须保留记录，交给取消收尾路径处理。
            return None
        rejected = [
            record
            for record in records
            if all(
                str(record.get("task_id", ""))
                != str(item.get("task_id", ""))
                for item in approved
            )
        ]
        if rejected:
            self.merge_queue.drop(rejected)
        return await self.merge_queue.flush_records(
            approved,
            sandbox=self.sandbox,
            root=self.root,
            allow_overlap=self.settings.orchestrator_allow_overlap,
            finalize=self.finalize,
        )

    async def flush_merges(self, *, force_all: bool = False) -> None:
        """按当前模式把待合并补丁落进主工作区。

        非增量：没有 implement 在飞才整批 flush。增量：按连通分量流水线推进，
        每次只取与在飞路径不相交的分量，review 完立刻合并。成功合并后更新
        `merged_paths`、标记 dirty/pending_verification，并刷新 worktree 基线；
        增量基线失败回退全量生成，正确性优先。
        """
        incremental = bool(
            getattr(self.settings, "orchestrator_incremental_merge", False)
            and not self.settings.orchestrator_allow_overlap
        )
        if incremental:
            # 即使本轮走整批 flush，也把路径缓存下来供 merged_paths 使用。
            await self._ensure_merge_paths()
        incremental_batch = bool(
            incremental and not force_all and self.in_flight
        )
        records: list[dict[str, Any]] = []
        if not incremental:
            # 旧行为：没有 implement 在飞才 flush。
            if not force_all and self.implement_active():
                return
            records = list(self.merge_queue.pending)
            merged_any = bool(await self._flush_approved(records))
        elif force_all or not self.in_flight:
            records = list(self.merge_queue.pending)
            merged_any = bool(await self._flush_approved(records))
        else:
            # 流水线：每次只取一个与在飞路径不相交的连通分量，
            # review 完立刻合并，不等其它分量。共享文件的分量仍整组走。
            merged_any = False
            while True:
                group = self.merge_queue.take_next_mergeable_group(
                    blocked_paths=self._inflight_paths(),
                    paths_by_task=self.merge_paths,
                )
                if not group:
                    break
                outcome = await self._flush_approved(group)
                if outcome is None:
                    # 取消/deadline：把该分量放回队列，交给收尾路径。
                    for record in group:
                        self.merge_queue.add(record)
                    break
                records.extend(group)
                merged_any = merged_any or outcome
            if not records:
                return
        if records:
            merged_ids = sorted(
                str(record.get("task_id", ""))
                for record in records
                if record.get("merged")
            )
            self.merge_batches.append(
                {
                    "tasks": sorted(
                        str(record.get("task_id", ""))
                        for record in records
                    ),
                    "merged": merged_ids,
                    "incremental": incremental_batch,
                }
            )
            self.merge_batches = self.merge_batches[-20:]
        if merged_any:
            new_paths: set[str] = set()
            for record in self.results:
                if (
                    record.get("role") != "implement"
                    or not record.get("merged")
                ):
                    continue
                record_task_id = str(record.get("task_id", ""))
                paths = set(self.merge_paths.get(record_task_id, []))
                paths.update(
                    str(path)
                    for path in (record.get("files") or [])
                    if str(path)
                )
                self.merged_paths.update(paths)
                new_paths.update(paths)
            self.dirty = True
            self.run_dirty = True
            self.pending_verification = True
            # 主工作区已变化：已有 base 时用上一个临时 commit + 新路径
            # 增量更新；否则留给下一次 implement 启动时全量生成。
            # 增量失败也回退到全量，正确性优先。
            pending_implement = any(
                str(task.get("role", "")) == "implement"
                and self.status.get(str(task["id"]), "pending")
                == "pending"
                for task in self.tasks
            )
            if (
                self.worktree_base
                and new_paths
                and pending_implement
            ):
                if not await self._refresh_worktree_base(new_paths):
                    self.worktree_base = ""
            else:
                self.worktree_base = ""

    def discard_merges(self, reason: str) -> None:
        """取消/失败收尾：未合并的补丁全部标 cancelled 并 finalize。"""
        self.merge_queue.discard(reason, self.finalize)

    async def abort_pending(
        self,
        *,
        pending_status: str,
        discard_reason: str,
        abandon_reason: str,
        timed_out: bool,
    ) -> None:
        """取消/超时收尾：落 pending 状态、停波次门、丢弃补丁、放弃在飞。

        implement 的补丁在取消时不会被合并（discard），保证不把未确认的改动
        带进主工作区。
        """
        for task in self.tasks:
            task_id = str(task["id"])
            if self.status.get(task_id, "pending") == "pending":
                self.status[task_id] = pending_status
                if pending_status == "blocked":
                    task["blocked_reason"] = abandon_reason
                    self.emit_blocked(task_id, abandon_reason)
        self._abort_wave_gates(abandon_reason)
        self.discard_merges(discard_reason)
        await self.abandon_inflight(
            reason=abandon_reason, timed_out=timed_out
        )
