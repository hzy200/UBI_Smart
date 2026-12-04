"""Fan-in：把并发 worker 的结果收敛成主 agent 可消费的上下文。

确定性排序/预算/截断是基线；`orchestrator_fanin_reducer` 打开时，只在
汇总接近预算或存在失败/冲突时调用一次 LLM 做可选压缩，失败回退基线。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig

from ubismart.config import Settings
from ubismart.graph.state import AgentState
from ubismart.orchestrator.artifacts import ArtifactStore, make_run_id
from ubismart.orchestrator.graph import mark_blocked
from ubismart.platform.blocking import run_blocking
from ubismart.protocol.messages import text_of
from ubismart.sandbox.wsl_exec import WslSandbox

_FANIN_STATUS_ORDER = {
    "failed": 0,
    "blocked": 0,
    "cancelled": 1,
    "partial": 2,
    "success": 3,
}

REDUCER_PROMPT = """\
你是编排器的汇总压缩器。把下面的 worker 汇总压缩成适合主 agent 阅读的简短文本：
- 必须保留失败/阻塞/取消、合并状态、冲突文件与关键文件/符号位置；
- 去掉重复解释，按重要性排序；
- 只输出压缩后的正文，不要 JSON，不要额外说明。
目标长度：不超过 {limit} 字。
"""


def _fanin_rank(result: dict[str, Any]) -> tuple[int, int, int, str]:
    """失败/阻塞优先，其次 partial，最后 success；同级按优先级/深度。"""
    status = _FANIN_STATUS_ORDER.get(str(result.get("status", "")), 4)
    return (
        status,
        -int(result.get("priority") or 0),
        -int(result.get("depth") or 0),
        str(result.get("task_id", "")),
    )


def _handoff_entry(
    result: dict[str, Any], artifact: str
) -> dict[str, Any]:
    """单条任务的稳定结构化交接。

    文本汇总会被预算截断；这份结构不截断关键字段（只做单字段上限），
    完整细节仍在 artifact 里。
    """
    verification = result.get("verification") or {}
    return {
        "task_id": str(result.get("task_id", "")),
        "role": str(result.get("role", "")),
        "status": str(result.get("status", "")),
        "attempt": max(1, int(result.get("attempt", 1) or 1)),
        "goal": str(result.get("goal", "")),
        "summary": str(result.get("summary", ""))[:1_000],
        "files": [str(item) for item in (result.get("files") or [])[:20]],
        "findings": [
            str(item) for item in (result.get("findings") or [])[:10]
        ],
        "sources": [
            dict(item)
            for item in (result.get("sources") or [])[:50]
            if isinstance(item, dict)
        ],
        "output_format": str(result.get("output_format") or ""),
        "output_path": str(result.get("output_path") or ""),
        "verification_status": str(verification.get("status") or ""),
        "verification_summary": str(
            verification.get("summary") or ""
        )[:500],
        "merged": bool(result.get("merged")),
        "merge_error": str(result.get("merge_error") or "")[:500],
        "artifact": artifact,
        "input_tokens": int(result.get("input_tokens") or 0),
        "output_tokens": int(result.get("output_tokens") or 0),
        "duration_ms": int(result.get("duration_ms") or 0),
        "merge_wait_ms": int(result.get("merge_wait_ms") or 0),
        "seed_files": [
            str(item) for item in (result.get("seed_files") or [])[:50]
        ],
        "seed_bytes": int(result.get("seed_bytes") or 0),
        "timed_out": bool(result.get("timed_out")),
        "scope_violations": [
            str(item) for item in (result.get("scope_violations") or [])[:20]
        ],
        "sub_result": dict(result.get("sub_result") or {}),
        "sub_signals": [
            dict(item)
            for item in (result.get("sub_signals") or [])[:20]
            if isinstance(item, dict)
        ],
    }


def _latest_results(
    results: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    # 同一任务可能重试多次：fan-in 只看最后一次尝试。
    """按 task_id 取每个任务最后一次尝试的结果。"""
    latest: dict[str, dict[str, Any]] = {}
    for result in results:
        task_id = str(result.get("task_id", ""))
        previous = latest.get(task_id)
        if previous is None or int(result.get("attempt", 1)) >= int(
            previous.get("attempt", 1)
        ):
            latest[task_id] = result
    return latest


def _merged_count(latest: dict[str, dict[str, Any]]) -> int:
    """统计已成功合并的实现类任务数。"""
    return sum(
        1
        for result in latest.values()
        if result.get("role") == "implement" and result.get("merged")
    )


def _file_overlaps(
    latest: dict[str, dict[str, Any]],
) -> dict[str, list[str]]:
    """找出被多个任务同时触碰的文件，供主 agent 注意潜在冲突。"""
    file_tasks: dict[str, list[str]] = {}
    for result in latest.values():
        for path in result.get("files") or []:
            file_tasks.setdefault(str(path), []).append(
                str(result.get("task_id", "?"))
            )
    return {
        path: task_ids
        for path, task_ids in file_tasks.items()
        if len(set(task_ids)) > 1
    }


def _unfinished_tasks(
    tasks: list[dict[str, Any]], status: dict[str, str]
) -> list[str]:
    """仍处于 pending/blocked/cancelled 的任务 id（未被真正执行）。"""
    return [
        task["id"]
        for task in tasks
        if status.get(task["id"], "pending")
        in {"pending", "blocked", "cancelled"}
    ]


def _artifact_key(result: dict[str, Any]) -> tuple[str, int]:
    """返回 (task_id, attempt) 作为产物索引键。"""
    return (
        str(result.get("task_id", "")),
        max(1, int(result.get("attempt", 1) or 1)),
    )


def _save_artifacts(
    *,
    settings: Settings,
    sandbox: WslSandbox | None,
    root: str,
    artifacts: bool,
    config: RunnableConfig,
    ordered: list[dict[str, Any]],
) -> tuple[str, dict[tuple[str, int], str], list[dict[str, Any]]]:
    """批量落盘 worker 结果，返回 run_id、`(task,attempt)→路径` 映射与卡片项。"""
    # 先落 artifact，再拼文本：文本里的「完整结果」路径必须指向已经存在
    # 的文件。落盘失败只影响可追溯性，不影响本次汇总。
    artifact_by_key: dict[tuple[str, int], str] = {}
    artifact_items: list[dict[str, Any]] = []
    run_id = ""
    if not (artifacts and sandbox is not None and root):
        return run_id, artifact_by_key, artifact_items
    thread_id = str(
        (((config or {}).get("configurable")) or {}).get("thread_id", "")
    )
    run_id = make_run_id(thread_id, time.strftime("%Y%m%dT%H%M%S"))
    store = ArtifactStore(sandbox, root, run_id)
    # 一次 write_many 落完整批，避免每个 worker 一次沙箱进程启动。
    rels = store.save_many(ordered)
    for result, rel in zip(ordered, rels, strict=True):
        if not rel:
            continue
        key = _artifact_key(result)
        artifact_by_key[key] = rel
        artifact_items.append(
            {
                "task_id": key[0],
                "attempt": key[1],
                "status": str(result.get("status", "")),
                "artifact_id": rel,
            }
        )
    return run_id, artifact_by_key, artifact_items


def _merge_note(result: dict[str, Any]) -> str:
    """生成实现任务的合并状态说明。"""
    if result.get("role") != "implement":
        return ""
    if result.get("merged"):
        return "，已合并"
    if result.get("merge_error"):
        return f"，合并失败：{result['merge_error'][:200]}"
    if result.get("patch_path"):
        return "，补丁未合并"
    return ""


def _render_sources(sources: list[Any]) -> str:
    """把来源引用渲染为 path#anchor 列表。"""
    rendered = []
    for source in sources[:8]:
        if not isinstance(source, dict):
            continue
        rendered.append(
            f"{source.get('path', '')}#{source.get('anchor', '')}"
        )
    return "、".join(rendered)


def _provenance_label(result: dict[str, Any], task_id: str) -> str:
    """区分宿主校验过的事实与 worker 模型的概括。

    - citations / sources 是宿主校验过的证据；
    - implement 已合并说明补丁被宿主应用；
    - verification=ok 说明自动验证跑过且通过。
    其余一律标“仅摘要”，避免主 agent 把模型概括当成事实。
    """
    citations = result.get("citations") or []
    if citations:
        return f"[已验证: {task_id}, citations={len(citations)}]"
    sources = result.get("sources") or []
    if sources:
        return f"[已验证: {task_id}, sources={len(sources)}]"
    verification = result.get("verification") or {}
    if str(verification.get("status") or "") == "ok":
        return f"[已验证: {task_id}, verification=ok]"
    if result.get("role") == "implement" and result.get("merged"):
        return f"[已验证: {task_id}, merged]"
    return f"[仅摘要: {task_id}，需核对]"


def _render_block(
    result: dict[str, Any],
    artifact_by_key: dict[tuple[str, int], str],
    per_task: int,
) -> str:
    """渲染单个任务在汇总上下文中的文本块。"""
    task_id = result.get("task_id", "?")
    role = result.get("role", "")
    state_text = result.get("status", "")
    attempt = int(result.get("attempt", 1))
    retry_note = f"（第 {attempt} 次尝试）" if attempt > 1 else ""
    summary = str(result.get("summary", "")).strip()
    merge_note = _merge_note(result)
    block_lines = [
        f"- {_provenance_label(result, str(task_id))} "
        f"({role}/{state_text}){retry_note}"
        f"{merge_note}: {summary}"
    ]
    files = result.get("files") or []
    if files:
        block_lines.append(
            "  相关文件：" + "、".join(str(f) for f in files[:8])
        )
    findings = result.get("findings") or []
    if findings:
        block_lines.append(
            "  发现：" + "；".join(str(f) for f in findings[:5])
        )
    sources = result.get("sources") or []
    if sources:
        rendered = _render_sources(sources)
        if rendered:
            block_lines.append("  引用：" + rendered)
    block = "\n".join(block_lines)
    block_lines = block.splitlines()
    if len(block_lines) > 12:
        block = (
            "\n".join(block_lines[:12])
            + f"\n  …（已省略 {len(block_lines) - 12} 行，完整结果见 artifact）"
        )
    artifact = artifact_by_key.get((str(task_id), attempt), "")
    artifact_line = f"\n  完整结果：{artifact}" if artifact else ""
    if len(block) + len(artifact_line) > per_task:
        keep = max(per_task - len(artifact_line), 0)
        block = block[:keep] + "…（任务摘要已截断）"
    return block + artifact_line


def _build_head(
    *,
    merged_count: int,
    overlaps: dict[str, list[str]],
    unfinished: list[str],
    artifact_items: list[dict[str, Any]],
    contract_note: str = "",
) -> list[str]:
    """构造汇总上下文开头的说明与统计。"""
    head = [
        "[编排器汇总]\n"
        "注意：标“已验证”的条目有宿主校验过的引用/合并/验证结果；"
        "标“仅摘要”的是 worker 模型生成的概括，引用前需核对。"
        "直接据此规划与实现，不要重复探索。"
    ]
    if contract_note:
        head.insert(0, contract_note)
    if merged_count:
        head[0] += (
            "\n以下实现任务已由 worker 完成并合并到主工作区；"
            "优先验证与最小修复，不要重做已完成部分。"
        )
    if overlaps:
        head.append("多 worker 关注同一文件：")
        for path, task_ids in list(overlaps.items())[:10]:
            head.append(f"- {path}（{', '.join(sorted(set(task_ids)))}）")
    if unfinished:
        head.append("未执行/阻塞的任务：" + "、".join(unfinished))
    if artifact_items:
        # 放在 blocks 之前：全局截断从尾部切，索引必须优先保留。
        head.append("worker 完整结果（可用 file_read 回读）：")
        for item in artifact_items[:10]:
            head.append(
                f"- {item['task_id']} 第 {item['attempt']} 次："
                f"{item['artifact_id']}"
            )
    return head


def _status_counts(
    status: dict[str, str],
) -> tuple[int, int, int, int]:
    """返回 (success, partial, cancelled, failed/blocked/cancelled) 计数。

    注意 `failed` 是失败/阻塞/取消的合计，取消又单列，避免两处口径不一。
    """
    completed = sum(1 for value in status.values() if value == "success")
    partial = sum(1 for value in status.values() if value == "partial")
    cancelled_count = sum(
        1 for value in status.values() if value == "cancelled"
    )
    failed = sum(
        1 for value in status.values()
        if value in {"failed", "blocked", "cancelled"}
    )
    return completed, partial, cancelled_count, failed


def _budget_note(state: AgentState) -> str:
    """摘要行里的 token 用量后缀；未设上限时为空串。"""
    budget_note = ""
    token_limit = int(state.get("token_budget_limit") or 0)
    token_spent = int(state.get("token_budget_spent") or 0)
    if token_limit > 0:
        budget_note = f"，token {token_spent}/{token_limit}"
        if state.get("token_budget_exhausted"):
            budget_note += "（预算耗尽）"
    return budget_note


def _token_budget(
    state: AgentState, token_limit: int, token_spent: int
) -> dict[str, Any]:
    """结构化 handoff 里的 token 预算块；未设上限时返回空字典。"""
    if token_limit <= 0:
        return {}
    return {
        "limit": token_limit,
        "spent": token_spent,
        "reserved": int(state.get("token_budget_reserved") or 0),
        "exhausted": bool(state.get("token_budget_exhausted")),
    }


def _build_handoff(
    *,
    run_id: str,
    ordered: list[dict[str, Any]],
    artifact_by_key: dict[tuple[str, int], str],
    unfinished: list[str],
    overlaps: dict[str, list[str]],
    completed: int,
    partial: int,
    cancelled_count: int,
    failed: int,
    merged_count: int,
    token_limit: int,
    token_spent: int,
    state: AgentState,
) -> dict[str, Any]:
    """组装 `orchestration_handoff`：不随文本预算截断的结构化交接契约。

    保留每个任务的稳定字段、契约/评审/预估/控制检查点/预算与计数；主
    agent 能据此映射回计划或按 artifact 路径回读完整细节。
    """
    return {
        "run_id": run_id,
        "tasks": [
            _handoff_entry(
                result, artifact_by_key.get(_artifact_key(result), "")
            )
            for result in ordered
        ],
        "contract": dict(state.get("contract") or {}),
        "contract_review": dict(state.get("contract_review") or {}),
        "contract_unknowns": list(state.get("contract_unknowns") or []),
        "plan_review_failed": bool(state.get("plan_review_failed")),
        "estimation_card": dict(state.get("estimation_card") or {}),
        "control_checkpoints": list(
            state.get("control_checkpoints") or []
        ),
        "budget_snapshot": dict(state.get("budget_snapshot") or {}),
        "budget_abort": dict(state.get("budget_abort") or {}),
        "unfinished": unfinished,
        "overlaps": {
            path: sorted(set(task_ids))
            for path, task_ids in overlaps.items()
        },
        "counts": {
            "completed": completed,
            "partial": partial,
            "failed": failed,
            "cancelled": cancelled_count,
            "merged": merged_count,
        },
        "token_budget": _token_budget(state, token_limit, token_spent),
    }


def make_synthesize_node(
    settings: Settings,
    *,
    sandbox: WslSandbox | None = None,
    root: str = "",
    artifacts: bool = False,
) -> Callable[[AgentState, RunnableConfig], Awaitable[dict[str, Any]]]:
    """构造确定性 fan-in 节点（不做 LLM 压缩）。

    收尾工作：标记依赖 blocked 的 pending 任务、按最后 attempt 汇总、
    落 artifact、拼出有预算上限的 `worker_context`/`worker_brief` 与结构化
    `orchestration_handoff`。返回的状态更新由 LangGraph 合并回 `AgentState`。
    """

    async def synthesize(
        state: AgentState, config: RunnableConfig
    ) -> dict[str, Any]:
        """汇总 worker 结果、冲突、未完成项与证据，返回状态更新与编排上下文。"""
        tasks = state.get("tasks") or []
        status = mark_blocked(tasks, state.get("task_status") or {})
        results = state.get("worker_results") or []

        latest = _latest_results(results)
        merged_count = _merged_count(latest)
        overlaps = _file_overlaps(latest)
        unfinished = _unfinished_tasks(tasks, status)

        limit = max(int(settings.orchestrator_context_chars), 500)
        ordered = sorted(latest.values(), key=_fanin_rank)
        per_task = max(200, limit // max(len(ordered), 1))

        # 落盘是同步沙箱 IO；下放线程，避免 fan-in 收尾阻塞事件循环。
        run_id, artifact_by_key, artifact_items = await run_blocking(
            _save_artifacts,
            settings=settings,
            sandbox=sandbox,
            root=root,
            artifacts=artifacts,
            config=config,
            ordered=ordered,
        )

        blocks = [
            _render_block(result, artifact_by_key, per_task)
            for result in ordered
        ]
        contract_note = ""
        unknowns = state.get("contract_unknowns") or []
        review = state.get("contract_review") or {}
        if unknowns:
            contract_note = (
                "[契约待澄清]\n本轮未执行任何任务；请先向用户确认：\n"
                + "\n".join(f"- {item}" for item in unknowns[:10])
            )
        elif state.get("plan_review_failed"):
            reasons = review.get("reasons") or []
            contract_note = (
                "[计划评审未通过]\n本轮未执行任何任务。原因：\n"
                + "\n".join(f"- {item}" for item in reasons[:10])
            )
        head = _build_head(
            merged_count=merged_count,
            overlaps=overlaps,
            unfinished=unfinished,
            artifact_items=artifact_items,
            contract_note=contract_note,
        )
        estimation = state.get("estimation_card") or {}
        if estimation:
            head.append(
                "[预估] P50 "
                f"{int(estimation.get('p50_wall_ms') or 0) / 1000:.0f}s / "
                f"{int(estimation.get('p50_tokens') or 0):,} tokens；P90 "
                f"{int(estimation.get('p90_wall_ms') or 0) / 1000:.0f}s / "
                f"{int(estimation.get('p90_tokens') or 0):,} tokens；"
                f"置信度 {estimation.get('confidence', '')}；"
                f"建议 {estimation.get('recommended', '')}"
            )
        budget_abort = state.get("budget_abort") or {}
        if budget_abort:
            head.append(
                "[预算熔断] "
                + str(budget_abort.get("reason", "预算耗尽"))
                + "；已完成："
                + "、".join(budget_abort.get("completed_tasks") or [])
                + "；未执行："
                + "、".join(budget_abort.get("blocked_tasks") or [])
                + "；建议："
                + str(budget_abort.get("suggestion", ""))
            )

        context = "\n".join([*head, *blocks])
        if len(context) > limit:
            context = context[:limit] + "\n…（汇总已截断）"

        completed, partial, cancelled_count, failed = _status_counts(status)
        budget_note = _budget_note(state)
        token_limit = int(state.get("token_budget_limit") or 0)
        token_spent = int(state.get("token_budget_spent") or 0)

        handoff = _build_handoff(
            run_id=run_id,
            ordered=ordered,
            artifact_by_key=artifact_by_key,
            unfinished=unfinished,
            overlaps=overlaps,
            completed=completed,
            partial=partial,
            cancelled_count=cancelled_count,
            failed=failed,
            merged_count=merged_count,
            token_limit=token_limit,
            token_spent=token_spent,
            state=state,
        )
        return {
            "task_status": status,
            "worker_context": context,
            "worker_brief": context,
            "orchestration_artifacts": artifact_items,
            "orchestration_handoff": handoff,
            "orchestrator_summary": (
                f"成功 {completed}，部分 {partial}，失败/阻塞 {failed}"
                f"（其中取消 {cancelled_count}），"
                f"已合并 {merged_count}，重叠文件 {len(overlaps)}"
                f"{budget_note}"
                + (
                    "；契约待澄清：" + "、".join(unknowns[:5])
                    if unknowns
                    else ""
                )
                + (
                    "；计划评审未通过"
                    if state.get("plan_review_failed")
                    else ""
                )
                + (
                    "；" + str(budget_abort.get("reason"))
                    if budget_abort
                    else ""
                )
            ),
            "orchestrator_completed": completed,
            "orchestrator_failed": failed,
        }

    return synthesize


def make_fan_in_node(
    settings: Settings,
    *,
    llm: BaseChatModel | None = None,
    sandbox: WslSandbox | None = None,
    root: str = "",
    artifacts: bool = False,
) -> Callable[[AgentState, RunnableConfig], Awaitable[dict[str, Any]]]:
    """异步 fan-in：确定性汇总 + 可选的一次 LLM 压缩。"""
    synthesize = make_synthesize_node(
        settings, sandbox=sandbox, root=root, artifacts=artifacts
    )

    async def fan_in(
        state: AgentState, config: RunnableConfig
    ) -> dict[str, Any]:
        """在汇总上下文超限或失败时可选调用 LLM 压缩，返回可能被压缩的状态更新。"""
        result = await synthesize(state, config)
        context = str(result.get("worker_context") or "")
        limit = max(int(settings.orchestrator_context_chars), 500)
        should_reduce = bool(
            settings.orchestrator_fanin_reducer
            and llm is not None
            and (
                int(result.get("orchestrator_failed") or 0) > 0
                or len(context) >= max(limit - 200, 300)
            )
        )
        if not should_reduce:
            return result

        target = max(200, limit // 2)
        try:
            response = await llm.ainvoke(
                [
                    SystemMessage(
                        content=REDUCER_PROMPT.format(limit=target)
                    ),
                    HumanMessage(content=context),
                ],
                config,
            )
            reduced = text_of(response).strip()
        except Exception:  # noqa: BLE001 - 压缩失败必须回退基线
            return result
        if not reduced:
            return result
        if len(reduced) > limit:
            reduced = reduced[:limit] + "\n…（汇总已截断）"
        updated = dict(result)
        updated["worker_context"] = reduced
        updated["worker_brief"] = reduced
        updated["orchestrator_summary"] = (
            str(result.get("orchestrator_summary", "")) + "，已压缩"
        )
        return updated

    return fan_in
