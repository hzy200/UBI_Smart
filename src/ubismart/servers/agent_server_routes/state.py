"""A3 状态路由：checkpoint/fork/rewind、记忆、审计、会话索引、恢复。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from ubismart.agent_protocol import AgentContext
from ubismart.audit.logger import audit_files_by_day, read_records_many
from ubismart.memory.longterm import MemoryError as MemoryStoreError
from ubismart.memory.sessions import SessionIndex
from ubismart.servers.agent_server_models import MemoryBody
from ubismart.servers.agent_server_support import _safe_tenant
from ubismart.session.run_compare import build_runs, compare_runs


@dataclass(frozen=True)
class StateDeps:
    """状态路由的依赖注入：上下文、runtime、运行态索引与审计目录。"""

    context: Callable[[Request], AgentContext]
    new_runtime: Callable[[AgentContext], Any]
    close_runtime: Callable[[Any], Awaitable[None]]
    reject_active: Callable[[AgentContext, str], None]
    audit_dir: Callable[[AgentContext], Path]
    states: dict


def _audit_paths(
    context: AgentContext, audit_dir: Callable[[AgentContext], Path]
) -> list[Path]:
    """按日期升序展开该租户的审计文件路径（供批量读取）。"""
    by_day = audit_files_by_day(audit_dir(context))
    return [
        path
        for day in sorted(by_day)
        for path in by_day[day]
    ]


def _register_run_started(app: FastAPI, deps: StateDeps) -> None:
    """注册 `/v1/run_started/{thread_id}`：返回最近运行起点。"""
    @app.get("/v1/run_started/{thread_id}")
    async def run_started(thread_id: str, request: Request) -> dict:
        """返回最近一次运行开始的时间戳前缀（用于按时间切分运行）。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return {
                "prefix": runtime.last_run_started_at(thread_id)
            }
        finally:
            await deps.close_runtime(runtime)

def _register_session_patch(app: FastAPI, deps: StateDeps) -> None:
    """注册 `/v1/sessions/{thread_id}/patch`：返回合并补丁文本。"""
    @app.get("/v1/sessions/{thread_id}/patch")
    async def session_patch(thread_id: str, request: Request) -> dict:
        """本轮改动的合并补丁。返回文本而非文件：A2 决定怎么呈现（下载/预览）。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return {"patch": runtime.session_patch(thread_id)}
        finally:
            await deps.close_runtime(runtime)

def _register_session_runs(app: FastAPI, deps: StateDeps) -> None:
    """注册 `/v1/sessions/{thread_id}/runs`：列出历史运行。"""
    @app.get("/v1/sessions/{thread_id}/runs")
    async def session_runs(
        thread_id: str, request: Request, limit: int = 20
    ) -> dict:
        """按审计记录切分并列出该会话的历史运行（最新 `limit` 条）。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            records = read_records_many(
                runtime.audit_files, thread_id=thread_id, limit=5000
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        finally:
            await deps.close_runtime(runtime)
        return {
            "runs": build_runs(
                [record.model_dump(mode="json") for record in records],
                limit=max(1, min(50, int(limit))),
            )
        }

def _register_compare_session_runs(app: FastAPI, deps: StateDeps) -> None:
    """注册运行对比路由：返回用量与逐文件 diff。"""
    @app.get("/v1/sessions/{thread_id}/runs/compare")
    async def compare_session_runs(
        thread_id: str,
        request: Request,
        left: int,
        right: int,
        max_files: int = 30,
    ) -> dict:
        """对比两次运行的用量与逐文件 diff；diff 取该运行最早的快照。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        size = max(1, min(50, int(max_files)))
        try:
            records = read_records_many(
                runtime.audit_files, thread_id=thread_id, limit=5000
            )
            try:
                data = compare_runs(
                    build_runs(
                        [
                            record.model_dump(mode="json")
                            for record in records
                        ],
                        limit=1000,
                    ),
                    left,
                    right,
                )
            except KeyError as exc:
                raise HTTPException(
                    status_code=404, detail=str(exc)
                ) from exc
            files = data["files"]
            truncated = max(0, len(files) - size)
            for item in files[:size]:
                for side in ("left", "right"):
                    info = item.get(side)
                    if not info or not info.get("snapshot_id"):
                        continue
                    try:
                        info["diff"] = runtime.diff_snapshot(
                            path=item["path"],
                            snapshot_id=info["snapshot_id"],
                        )[:200_000]
                    except Exception:  # noqa: BLE001
                        info["diff"] = ""
            data["files"] = files[:size]
            data["truncated_files"] = truncated
            return data
        finally:
            await deps.close_runtime(runtime)

def _register_checkpoints(app: FastAPI, deps: StateDeps) -> None:
    """注册 checkpoint 列表路由。"""
    @app.get("/v1/checkpoints/{thread_id}")
    async def checkpoints(
        thread_id: str, request: Request, limit: int = 20
    ) -> dict:
        """列出该会话的 checkpoint（供 fork/rewind 选择）。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            found = await runtime.checkpoints(
                thread_id, limit=max(1, limit)
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        finally:
            await deps.close_runtime(runtime)
        return {"checkpoints": found}

def _register_fork(app: FastAPI, deps: StateDeps) -> None:
    """注册分叉路由：从 checkpoint 派生新 thread。"""
    @app.post("/v1/fork/{thread_id}")
    async def fork(
        thread_id: str,
        request: Request,
        checkpoint_id: str = "",
    ) -> dict:
        """从指定 checkpoint 分叉出新 thread（历史保留）；运行中拒绝。"""
        context = deps.context(request)
        deps.reject_active(context, thread_id)
        runtime = deps.new_runtime(context)
        try:
            target = await runtime.fork(
                thread_id, checkpoint_id=checkpoint_id
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            await deps.close_runtime(runtime)
        return {"thread_id": target}

def _register_rewind(app: FastAPI, deps: StateDeps) -> None:
    """注册回退路由：状态回退到更早 checkpoint。"""
    @app.post("/v1/rewind/{thread_id}")
    async def rewind(
        thread_id: str,
        request: Request,
        steps: int = 1,
        checkpoint_id: str = "",
    ) -> dict:
        """回退会话状态到前 `steps` 个 checkpoint（不影响文件内容）。"""
        context = deps.context(request)
        deps.reject_active(context, thread_id)
        runtime = deps.new_runtime(context)
        try:
            found = await runtime.rewind(
                thread_id,
                checkpoint_id=checkpoint_id,
                steps=max(1, steps),
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            await deps.close_runtime(runtime)
        return {"checkpoint_id": found}

def _register_memory(app: FastAPI, deps: StateDeps) -> None:
    """注册长期记忆读取路由。"""
    @app.get("/v1/memory")
    async def memory(request: Request, scope: str = "project") -> dict:
        """读取长期记忆事实（project/global 等作用域）。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return {"facts": runtime.memories(scope=scope)}
        finally:
            await deps.close_runtime(runtime)

def _register_memory_write(app: FastAPI, deps: StateDeps) -> None:
    """注册记忆变更路由（remember/forget/clear/pin/priority）。"""
    @app.post("/v1/memory")
    async def memory_write(body: MemoryBody, request: Request) -> dict:
        """执行记忆变更（remember/forget/clear/pin/priority），返回最新事实。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        internal = body.thread_id
        try:
            if body.action == "remember":
                facts = runtime.remember(
                    body.text, thread_id=internal, scope=body.scope
                )
            elif body.action == "forget":
                facts = runtime.forget(
                    body.index, thread_id=internal, scope=body.scope
                )
            elif body.action == "clear":
                facts = runtime.clear_memory(
                    thread_id=internal, scope=body.scope
                )
            elif body.action == "pin":
                facts = runtime.pin_memory(
                    body.index,
                    pinned=body.pinned,
                    thread_id=internal,
                    scope=body.scope,
                )
            else:
                facts = runtime.set_memory_priority(
                    body.index,
                    body.priority,
                    thread_id=internal,
                    scope=body.scope,
                )
        except (IndexError, ValueError, MemoryStoreError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            await deps.close_runtime(runtime)
        return {"facts": facts}

def _register_audit(app: FastAPI, deps: StateDeps) -> None:
    """注册审计记录读取路由。"""
    @app.get("/v1/audit")
    async def audit(
        request: Request, thread_id: str = "", limit: int = 100
    ) -> dict:
        """读取审计记录（可按 thread 过滤）；读盘下放线程池。"""
        context = deps.context(request)
        records = await asyncio.to_thread(
            read_records_many,
            _audit_paths(context, deps.audit_dir),
            thread_id=thread_id or None,
            limit=max(1, limit),
        )
        return {
            "records": [
                record.model_dump(mode="json") for record in records
            ]
        }

def _register_sessions(app: FastAPI, deps: StateDeps) -> None:
    """注册会话索引列表路由。"""
    @app.get("/v1/sessions")
    async def sessions(
        request: Request, limit: int = 50, q: str = ""
    ) -> dict:
        """从会话索引列出会话，按标题/thread/工作区做子串过滤。"""
        context = deps.context(request)
        infos = SessionIndex(deps.audit_dir(context)).list(limit=0)
        query = q.strip().lower()
        rows = [
            {
                "thread_id": info.thread_id,
                "title": info.title,
                "workspace": info.workspace,
                "last_active": info.last_seen,
                "prompts": info.prompts,
                "tool_calls": info.tool_calls,
                "runs": info.runs,
                "interrupted": info.interrupted,
            }
            for info in infos
            if not query
            or query in info.title.lower()
            or query in info.thread_id.lower()
            or query in info.workspace.lower()
        ]
        return {"sessions": rows[: max(1, limit)]}

def _recovery_status(state: Any, info: Any) -> str:
    """推导恢复中心状态：paused/running/interrupted，或空串表示无需恢复。"""
    if state is not None and state.suspended:
        return "paused"
    if state is not None and not state.done:
        return "running"
    if info.interrupted:
        return "interrupted"
    return ""


async def _recovery_approvals(
    deps: StateDeps, context: AgentContext, thread_id: str
) -> int:
    """临时构造 runtime 统计待审批数；单个会话失败按 0 处理（不影响列表）。"""
    temporary = None
    try:
        temporary = deps.new_runtime(context)
        found = await temporary.pending_approvals(thread_id)
        return len(found)
    except Exception:  # noqa: BLE001 - 单个会话失败不影响列表
        return 0
    finally:
        if temporary is not None:
            try:
                await deps.close_runtime(temporary)
            except Exception:  # noqa: BLE001
                pass


def _register_recovery(app: FastAPI, deps: StateDeps) -> None:
    """注册恢复中心路由：列出可恢复会话与待审批数。"""
    @app.get("/v1/recovery")
    async def recovery(request: Request) -> dict:
        """恢复中心：列出暂停/运行中/异常中断的会话及待审批数。

        待审批统计最多检查 10 个会话，避免列表接口触发全量 runtime 构造。
        """
        context = deps.context(request)
        infos = SessionIndex(deps.audit_dir(context)).list(limit=50)
        items: list[dict] = []
        approval_checks = 0
        for info in infos:
            state = deps.states.get(
                (_safe_tenant(context.tenant), info.thread_id)
            )
            status = _recovery_status(state, info)
            if not status:
                continue
            approvals = 0
            if (
                status in {"paused", "interrupted"}
                and approval_checks < 10
            ):
                approval_checks += 1
                approvals = await _recovery_approvals(
                    deps, context, info.thread_id
                )
            items.append(
                {
                    "thread_id": info.thread_id,
                    "title": info.title or info.thread_id,
                    "workspace": info.workspace,
                    "last_active": info.last_seen,
                    "status": status,
                    "recoverable": status in {"paused", "interrupted"},
                    "approvals": approvals,
                }
            )
        return {"items": items}


def register_state_routes(app: FastAPI, deps: StateDeps) -> None:
    """按组注册全部状态/记忆/审计/会话索引路由。"""
    _register_run_started(app, deps)
    _register_session_patch(app, deps)
    _register_session_runs(app, deps)
    _register_compare_session_runs(app, deps)
    _register_checkpoints(app, deps)
    _register_fork(app, deps)
    _register_rewind(app, deps)
    _register_memory(app, deps)
    _register_memory_write(app, deps)
    _register_audit(app, deps)
    _register_sessions(app, deps)
    _register_recovery(app, deps)
