"""tools 节点：执行模型请求的工具调用，把结果包成 ToolMessage 回灌。

**这里是所有工具执行的唯一咽喉，也是安全策略的强制执行点。**

approval_gate 只负责"决定"（放行/询问/拒绝），真正拦住调用的是这里：
没有拿到 auto 或 approved 的调用一律不执行，只回一条说明给模型。
两者分开的好处是判定逻辑保持纯函数，而执行侧的检查无法被绕过。

单个工具抛异常不会中断整张图 —— 错误信息会作为工具结果返回给模型，
让模型有机会自行纠正（这是失败驱动修复循环的基础）。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool

from ubismart.agents.explore import DelegateRunner, render_subagent_result
from ubismart.execution.context import tool_execution_context
from ubismart.graph.nodes.approve import tool_level
from ubismart.graph.plan import EXPLORE, current_step_kind
from ubismart.graph.state import AgentState
from ubismart.platform.blocking import run_blocking
from ubismart.platform.concurrency import ConcurrencyGovernor
from ubismart.protocol.messages import last_human_text
from ubismart.sandbox.policy import APPROVED, AUTO, DENIED, DENY, CommandLevel
from ubismart.session.tool_journal import (
    ToolJournal,
    replayed_artifact,
    unknown_result_artifact,
)
from ubismart.tools.artifacts import (
    CallArtifact,
    FileArtifact,
    ShellArtifact,
    pack,
    unpack,
)
from ubismart.tools.delegate import DELEGATE_EXPLORE
from ubismart.tools.deps import DEPS_INSTALL
from ubismart.tools.files import (
    COPY_TOOL_NAME,
    DELETE_TOOL_NAME,
    EDIT_MANY_TOOL_NAME,
    EDIT_TOOL_NAME,
    LIST_TOOL_NAME,
    MKDIR_TOOL_NAME,
    MOVE_TOOL_NAME,
    READ_TOOL_NAME,
    RESTORE_TOOL_NAME,
    WRITE_TOOL_NAME,
)
from ubismart.tools.git import GIT_ADD, GIT_COMMIT
from ubismart.tools.host_exec import HOST_EXEC_TOOL_NAME
from ubismart.tools.shell import SHELL_TOOL_NAME
from ubismart.tools.testrun import RUN_TESTS_TOOL

# 这些工具接受 cwd 参数；模型没显式给出时，用图状态里的当前工作目录补上，
# 保证工具跟着会话走，而不是固定在构造时的默认值。
CWD_INJECTED_TOOLS = frozenset({SHELL_TOOL_NAME})

# 成功的这些调用会改变工作区，本步因此需要跑一次验证
MUTATING_TOOLS = frozenset(
    {
        WRITE_TOOL_NAME,
        EDIT_TOOL_NAME,
        EDIT_MANY_TOOL_NAME,
        RESTORE_TOOL_NAME,
        MOVE_TOOL_NAME,
        COPY_TOOL_NAME,
        DELETE_TOOL_NAME,
        MKDIR_TOOL_NAME,
        GIT_ADD,
        GIT_COMMIT,
        DEPS_INSTALL,
    }
)

# 允许实际执行的审批结果
_EXECUTABLE = frozenset({AUTO, APPROVED})

# 文件工具的产出是 FileArtifact；其余工具（git_commit / deps_install / run_tests…）
# 的产出是 CallArtifact。事件层据此选对标签，别把前者安到后者头上。
_FILE_TOOLS = frozenset(
    {
        READ_TOOL_NAME,
        WRITE_TOOL_NAME,
        EDIT_TOOL_NAME,
        RESTORE_TOOL_NAME,
        MOVE_TOOL_NAME,
        COPY_TOOL_NAME,
        DELETE_TOOL_NAME,
        MKDIR_TOOL_NAME,
        LIST_TOOL_NAME,
    }
)

# 只有这些文件工具会改变文件内容，需要把路径记进 stale_paths。
# list/mkdir 不改变已有文件的读取结果，不需要让模型重读。
_STALE_TOOLS = frozenset(
    {
        WRITE_TOOL_NAME,
        EDIT_TOOL_NAME,
        EDIT_MANY_TOOL_NAME,
        RESTORE_TOOL_NAME,
        MOVE_TOOL_NAME,
        COPY_TOOL_NAME,
        DELETE_TOOL_NAME,
    }
)

_DENIED_TEXT = (
    "用户拒绝了这条命令，未执行任何操作。\n"
    "请换一种风险更低的方式达成同样的目的，或者直接向用户说明你需要什么授权。"
)

# 经 shell 的改动不会生成快照/FileChanged —— 提示模型改用受控的文件工具
_SHELL_MUTATION_NOTE = (
    "\n提示：这条命令改动了工作区，但**没有快照留底**，无法用 file_restore 回滚。"
    "后续改动请改用 file_write / file_edit，才能被记录并可回滚。"
)


def _needs_journal(name: str, args: dict[str, Any]) -> bool:
    """这次调用是否可能产生不可逆副作用。

    只读工具不需要日志；写文件、git、依赖安装、测试执行（会跑工作区代码）
    以及写入类 shell 命令需要，避免崩溃恢复时重复执行。
    """
    if name in {RUN_TESTS_TOOL, HOST_EXEC_TOOL_NAME}:
        return True
    if name in MUTATING_TOOLS:
        return True
    if name == SHELL_TOOL_NAME:
        return tool_level(name, args) >= CommandLevel.LOW_WRITE
    return False


def _mutates_workspace(name: str, args: dict[str, Any]) -> bool:
    """这次调用是否改动了工作区 —— 决定本步要不要跑验证。

    只认工具名会漏掉经 shell 的修改（`sed -i` / `git add` / `mkdir`…）：
    那些调用同样改了文件，却不会置 `dirty`，verify 就被跳过了。
    """
    if name in {HOST_EXEC_TOOL_NAME, *MUTATING_TOOLS}:
        return True
    if name == SHELL_TOOL_NAME:
        return tool_level(name, args) >= CommandLevel.LOW_WRITE
    return False
_POLICY_DENIED_TEXT = (
    "该命令被会话策略拒绝，未执行任何操作。\n"
    "当前会话没有开放这个风险等级，请改用更低风险的方式。"
)
_NOT_APPROVED_TEXT = (
    "该调用没有获得审批记录，出于安全考虑未执行。\n"
    "这通常是编排层的问题，请换一种做法或告知用户。"
)


def _denied_artifact(name: str, args: dict[str, Any], decision: str) -> dict[str, Any]:
    """拒绝也要产出结构化产物，否则事件层与审计层会缺一条记录。

    按工具种类分派：shell → ShellArtifact，文件工具 → FileArtifact，
    其余（git_commit / deps_install / run_tests…）→ CallArtifact。
    全都塞进 FileArtifact 会让被拒的 git commit 在事件里被标成「文件工具」。
    """
    level = tool_level(name, args)
    if name == SHELL_TOOL_NAME:
        return ShellArtifact(
            command=str(args.get("command", "")),
            ok=False,
            rejected=True,
            level=int(level),
            level_label=level.label,
            decision=decision,
        ).model_dump()
    if name in _FILE_TOOLS:
        return FileArtifact(
            path=str(args.get("path", "")),
            action="deny",
            ok=False,
            rejected=True,
            decision=decision,
        ).model_dump()
    return CallArtifact(
        tool=name,
        ok=False,
        rejected=True,
        level=int(level),
        level_label=level.label,
        decision=decision,
    ).model_dump()


@dataclass
class _InvokeOutcome:
    """一次工具调用的结果，以及是否需要强制标记工作区脏。

    finalized=True 表示 content 已可原样回灌（日志中只看到 started 的情况），
    不再补 decision、不再走变更追踪。
    """

    content: str
    artifact: Any
    ok: bool
    force_dirty: bool = False
    finalized: bool = False


def _denied_tool_message(
    call_id: str, name: str, args: dict[str, Any], decision: str | None
) -> ToolMessage:
    """审批未通过的调用：只回说明，绝不执行。"""
    if decision == DENIED:
        content, recorded = _DENIED_TEXT, DENIED
    elif decision == DENY:
        content, recorded = _POLICY_DENIED_TEXT, DENY
    else:
        content, recorded = _NOT_APPROVED_TEXT, "missing"
    artifact = _denied_artifact(name, args, recorded)
    return ToolMessage(
        content=pack(content, artifact),
        tool_call_id=call_id,
        name=name,
        artifact=artifact,
    )


def _delegate_unavailable(
    call_id: str,
    name: str,
    args: dict[str, Any],
    *,
    delegate_runner: DelegateRunner | None,
    delegation_allowed: bool,
    on_explore_step: bool,
    delegate_calls: int,
    effective_max: int,
) -> ToolMessage:
    """未进入并发批次的委派调用：给模型一个可执行的解释。"""
    if delegate_runner is None:
        content = "探索子智能体未启用（AGENT_EXPLORE_ENABLED=false）。"
        artifact = None
    elif not delegation_allowed:
        content = (
            "当前运行未启用探索委派（仓库规模较小、委派策略关闭，"
            "或本次任务已由编排 worker 覆盖）；"
            "请直接使用 file_read / search_code / find_files。"
        )
        artifact = None
    elif not on_explore_step:
        content = (
            "只有探索步（kind=explore）可以委派；"
            "当前步骤请自己完成，不要调用 delegate_explore。"
        )
        artifact = None
    elif delegate_calls >= effective_max:
        content = (
            f"本任务最多委派 {effective_max} 次探索，"
            "已达到上限，请自行使用只读工具或结束这一步。"
        )
        artifact = _denied_artifact(name, args, "rejected")
        return ToolMessage(
            content=pack(content, artifact),
            tool_call_id=call_id,
            name=name,
            artifact=artifact,
        )
    else:
        # 正常不可达：预扫描只在「可执行 + 有预算」时入队。
        content = "探索子智能体调用未被调度（内部状态不一致）。"
        artifact = None
    return ToolMessage(
        content=content, tool_call_id=call_id, name=name, artifact=artifact
    )


def _record_stale(
    name: str,
    args: dict[str, Any],
    artifact: dict[str, Any],
    stale_paths: list[str],
) -> list[str]:
    """把本次改动涉及的文件记进 stale_paths（只留最近 50 个）。"""
    artifact_files = artifact.get("files")
    if isinstance(artifact_files, list) and artifact_files:
        changed_paths = [str(item) for item in artifact_files]
    else:
        changed_paths = [str(artifact.get("path") or args.get("path") or "")]
    if name in {MOVE_TOOL_NAME, COPY_TOOL_NAME}:
        changed_paths.append(str(args.get("source") or ""))
    for changed in changed_paths:
        if changed and changed not in stale_paths:
            stale_paths.append(changed)
            del stale_paths[:-50]
    return stale_paths


@dataclass
class _ToolDeps:
    tool_map: dict[str, BaseTool]
    delegate_runner: DelegateRunner | None
    max_delegate_calls: int
    max_concurrent_agents: int
    max_concurrent_tools: int
    journal: ToolJournal | None
    governor: ConcurrencyGovernor | None
    # (thread_id, call_id, full_text) -> artifact 相对路径
    artifact_writer: Callable[[str, str, str], str] | None = None


TOOL_TEXT_MAX_CHARS = 6_000
TOOL_TEXT_MAX_LINES = 80
# 给模型看的 artifact 只保留关键字段；完整 artifact 仍在 ToolMessage.artifact。
_MODEL_ARTIFACT_KEYS = (
    "kind",
    "ok",
    "partial",
    "path",
    "action",
    "bytes_written",
    "lines_read",
    "lines_total",
    "added",
    "removed",
    "snapshot_id",
    "command",
    "exit_code",
    "timed_out",
    "rejected",
    "level",
    "level_label",
    "files",
    "duration_ms",
    "decision",
    "error",
    "note",
    "diff",
)


def _model_artifact(artifact: dict[str, Any]) -> dict[str, Any]:
    compact: dict[str, Any] = {}
    for key in _MODEL_ARTIFACT_KEYS:
        if key not in artifact:
            continue
        value = artifact[key]
        if key == "diff":
            # 小 diff 直接给模型；大 diff 只在 artifact/工具文本里，避免
            # 把整份补丁塞进上下文。
            if isinstance(value, str) and len(value) > 800:
                continue
        if isinstance(value, str) and len(value) > 300:
            value = value[:300] + "…"
        elif isinstance(value, list):
            value = value[:20]
        compact[key] = value
    return compact


async def _clip_tool_text(
    ctx: _ToolDeps,
    thread_id: str,
    call_id: str,
    name: str,
    text: str,
) -> str:
    """大结果只回灌前 N 行/字符，并把完整内容落 artifact。

    模型需要细节时用 `file_read` 回读 artifact；没有 writer 时退化为
    明确的截断提示，避免把整份 diff/文件塞进历史。
    """
    lines = text.splitlines()
    if (
        len(text) <= TOOL_TEXT_MAX_CHARS
        and len(lines) <= TOOL_TEXT_MAX_LINES
    ):
        return text
    clipped = "\n".join(lines[:TOOL_TEXT_MAX_LINES])
    if len(clipped) > TOOL_TEXT_MAX_CHARS:
        clipped = clipped[:TOOL_TEXT_MAX_CHARS]
    pointer = ""
    if ctx.artifact_writer is not None:
        try:
            rel = await run_blocking(
                ctx.artifact_writer, thread_id, call_id, text
            )
        except Exception:  # noqa: BLE001 - 落盘失败只影响可追溯性
            rel = ""
        if rel:
            pointer = f"\n完整结果：{rel}（可用 file_read 回读）"
    if not pointer:
        pointer = (
            f"\n…（已截断，完整内容共 {len(lines)} 行；"
            "可用 file_read offset/limit 回读文件或缩小命令输出）"
        )
    return clipped + pointer


async def _run_delegate(
    ctx: _ToolDeps,
    call_id: str,
    args: dict[str, Any],
    decision: str,
    *,
    state: AgentState,
    parent_request: str,
    cwd: str,
    config: RunnableConfig,
    semaphore: asyncio.Semaphore,
) -> ToolMessage:
    runner = ctx.delegate_runner
    assert runner is not None
    async with semaphore:
        try:
            sub = await runner(
                args={
                    **args,
                    # 子智能体也遵守同一批项目约定与指令
                    "memories": state.get("memories") or [],
                    "instructions": state.get("project_instructions")
                    or "",
                },
                call_id=call_id,
                parent_request=parent_request,
                cwd=cwd,
                config=config,
            )
            sub.decision = decision
            return ToolMessage(
                content=pack(render_subagent_result(sub), sub),
                tool_call_id=call_id,
                name=DELEGATE_EXPLORE,
                artifact=sub.model_dump(),
            )
        except Exception as exc:  # noqa: BLE001 - 单个子智能体失败不拖垮其它
            return ToolMessage(
                content=f"工具执行异常：{type(exc).__name__}: {exc}",
                tool_call_id=call_id,
                name=DELEGATE_EXPLORE,
                artifact=None,
            )


async def _schedule_delegates(
    ctx: _ToolDeps,
    calls: list[dict[str, Any]],
    approvals: dict[str, str],
    state: AgentState,
    config: RunnableConfig,
    *,
    parent_request: str,
    cwd: str,
    delegation_allowed: bool,
    on_explore_step: bool,
    remaining: int,
) -> tuple[dict[str, ToolMessage], int]:
    """同一条消息里的多个 delegate 并发执行（fan-out）。

    先预扫描并占预算，再一次性 gather。预扫描保证：
      - 被拒/未批准/当前不允许委派的调用不占预算；
      - 超出有效预算的调用按原始顺序被拒绝；
      - 结果按 call_id 回填，与 ToolMessage 的配对语义一致。
    """
    jobs: list[tuple[str, dict[str, Any], str]] = []
    for call in calls:
        if str(call.get("name", "")) != DELEGATE_EXPLORE:
            continue
        call_id = str(call.get("id", ""))
        decision = approvals.get(call_id)
        if (
            decision not in _EXECUTABLE
            or ctx.delegate_runner is None
            or not delegation_allowed
            or not on_explore_step
            or remaining <= 0
        ):
            continue
        jobs.append((call_id, dict(call.get("args") or {}), decision))
        remaining -= 1

    messages: dict[str, ToolMessage] = {}
    if not jobs:
        return messages, 0

    semaphore = asyncio.Semaphore(max(1, int(ctx.max_concurrent_agents)))
    outcomes = await asyncio.gather(
        *(
            _run_delegate(
                ctx,
                *job,
                state=state,
                parent_request=parent_request,
                cwd=cwd,
                config=config,
                semaphore=semaphore,
            )
            for job in jobs
        ),
        return_exceptions=True,
    )
    for (call_id, _args, _decision), outcome in zip(
        jobs, outcomes, strict=True
    ):
        if isinstance(outcome, BaseException):
            messages[call_id] = ToolMessage(
                content=f"工具执行异常：{type(outcome).__name__}: {outcome}",
                tool_call_id=call_id,
                name=DELEGATE_EXPLORE,
                artifact=None,
            )
        else:
            messages[call_id] = outcome
    return messages, len(jobs)


def _parallel_job(
    call: dict[str, Any],
    approvals: dict[str, str],
    state: AgentState,
    tool_map: dict[str, BaseTool],
) -> tuple[str, str, dict[str, Any], str] | None:
    name = str(call.get("name", ""))
    call_id = str(call.get("id", ""))
    decision = approvals.get(call_id)
    if decision not in _EXECUTABLE or name == DELEGATE_EXPLORE:
        return None
    if name not in tool_map:
        return None
    args = dict(call.get("args", {}) or {})
    if (
        name in CWD_INJECTED_TOOLS
        and args.get("cwd") is None
        and state.get("cwd")
    ):
        args["cwd"] = state["cwd"]
    if tool_level(name, args) != CommandLevel.READ:
        return None
    return call_id, name, args, decision


async def _run_read_only(
    ctx: _ToolDeps,
    call_id: str,
    name: str,
    args: dict[str, Any],
    decision: str,
    *,
    config: RunnableConfig,
    thread_id: str,
    tool_pool: Any,
    tool_semaphore: asyncio.Semaphore | None,
    tool_timeout: float | None,
) -> ToolMessage:
    tool = ctx.tool_map[name]
    started_at = time.perf_counter()
    try:
        if tool_pool is not None:
            async with tool_pool.lease(priority=10, timeout=tool_timeout):
                with tool_execution_context(thread_id, call_id):
                    content, artifact = unpack(
                        await run_blocking(
                            tool.invoke, args, config
                        )
                    )
        else:
            async with tool_semaphore:  # type: ignore[union-attr]
                with tool_execution_context(thread_id, call_id):
                    content, artifact = unpack(
                        await run_blocking(
                            tool.invoke, args, config
                        )
                    )
    except Exception as exc:  # noqa: BLE001
        content = f"工具执行异常：{type(exc).__name__}: {exc}"
        artifact = None
    content = await _clip_tool_text(
        ctx, thread_id, call_id, name, content
    )
    if isinstance(artifact, dict):
        artifact["duration_ms"] = int(
            (time.perf_counter() - started_at) * 1000
        )
        artifact["decision"] = decision
        content = pack(content, _model_artifact(artifact))
    return ToolMessage(
        content=content,
        tool_call_id=call_id,
        name=name,
        artifact=artifact,
    )


async def _schedule_read_only(
    ctx: _ToolDeps,
    calls: list[dict[str, Any]],
    approvals: dict[str, str],
    state: AgentState,
    config: RunnableConfig,
    thread_id: str,
) -> dict[str, ToolMessage]:
    """同一条消息里的多个只读工具并发执行。

    写工具、未知工具与审批未通过的调用不进入这里，仍走串行路径。
    """
    parallel_jobs = [
        job
        for call in calls
        if (job := _parallel_job(
            call, approvals, state, ctx.tool_map
        )) is not None
    ]

    parallel_messages: dict[str, ToolMessage] = {}
    if len(parallel_jobs) <= 1:
        return parallel_messages

    governor = ctx.governor
    tool_pool = governor.tool if governor is not None else None
    tool_semaphore = (
        None
        if tool_pool is not None
        else asyncio.Semaphore(max(1, int(ctx.max_concurrent_tools)))
    )
    tool_timeout = (
        float(
            getattr(
                governor.settings,
                "concurrency_worker_timeout_s",
                60.0,
            )
            or 60.0
        )
        if governor is not None
        else None
    )

    outcomes = await asyncio.gather(
        *(
            _run_read_only(
                ctx,
                *job,
                config=config,
                thread_id=thread_id,
                tool_pool=tool_pool,
                tool_semaphore=tool_semaphore,
                tool_timeout=tool_timeout,
            )
            for job in parallel_jobs
        ),
        return_exceptions=True,
    )
    for (call_id, name, _args, _decision), outcome in zip(
        parallel_jobs, outcomes, strict=True
    ):
        if isinstance(outcome, BaseException):
            parallel_messages[call_id] = ToolMessage(
                content=f"工具执行异常：{type(outcome).__name__}: {outcome}",
                tool_call_id=call_id,
                name=name,
                artifact=None,
            )
        else:
            parallel_messages[call_id] = outcome
    return parallel_messages


async def _invoke(
    ctx: _ToolDeps,
    call_id: str,
    name: str,
    args: dict[str, Any],
    tool: BaseTool,
    config: RunnableConfig,
    thread_id: str,
) -> _InvokeOutcome:
    """执行一次工具调用；有副作用的调用先查日志，避免崩溃恢复时重复执行。"""
    journal = ctx.journal
    use_journal = journal is not None and _needs_journal(name, args)
    # journal 是宿主侧文件 IO；控制面只 await 线程池结果，不在事件循环
    # 里做 stat/lock/append。
    record = (
        await run_blocking(
            journal.lookup,
            thread_id,
            call_id,
            tool=name,
            args=args,
        )
        if use_journal
        else None
    )
    if record is not None and record.get("event") == "started":
        # 只看到 started：副作用可能已经发生，也可能没有。重放不安全，
        # 明确告诉模型“结果未知”，并强制本步进入验证。
        content = (
            "上一次执行在工具返回前中断，结果未知。"
            "为避免重复副作用，本次没有自动重放；请先检查文件/git 状态，"
            "再决定是否重新执行。"
        )
        artifact = unknown_result_artifact(name)
        artifact["duration_ms"] = 0
        return _InvokeOutcome(
            content, artifact, ok=False, force_dirty=True, finalized=True
        )

    if record is not None and record.get("event") == "finished":
        content = str(record.get("content") or "")
        if record.get("content_truncated"):
            content += "\n（日志中的结果已截断）"
        return _InvokeOutcome(
            content,
            replayed_artifact(record, name),
            ok=bool(record.get("ok", True)),
        )

    if use_journal and journal is not None:
        await run_blocking(
            journal.begin, thread_id, call_id, name, args
        )
    started_at = time.perf_counter()
    artifact: Any = None
    try:
        # 现有工具/沙箱是同步的：放进线程池，避免阻塞事件循环。
        with tool_execution_context(thread_id, call_id):
            content, artifact = unpack(
                await run_blocking(tool.invoke, args, config)
            )
        ok = artifact.get("ok", True) if isinstance(artifact, dict) else True
    except Exception as exc:  # noqa: BLE001 - 工具失败要回灌给模型而非中断
        content = f"工具执行异常：{type(exc).__name__}: {exc}"
        ok = False
    duration_ms = int((time.perf_counter() - started_at) * 1000)
    if isinstance(artifact, dict):
        artifact["duration_ms"] = duration_ms
    if use_journal and journal is not None:
        await run_blocking(
            journal.finish,
            thread_id,
            call_id,
            name,
            ok=bool(ok),
            content=content,
            artifact=artifact,
            args=args,
        )
    return _InvokeOutcome(content, artifact, ok)


def _track_mutation(
    name: str,
    args: dict[str, Any],
    artifact: dict[str, Any],
    content: str,
    dirty: bool,
    run_dirty: bool,
    file_dirty: bool,
    stale_paths: list[str],
) -> tuple[bool, bool, bool, list[str], str]:
    # "改动了工作区"与"这次调用成功了"是两件事，不能互相否决。
    # shell 尤其如此：sed -i 改完了才失败、gcc 出了产物才报错，
    # 非零退出不代表没动过文件 —— 那种情况下跳过验证最危险。
    # 文件工具则相反：ok=False 就是没写成（路径越界、替换没命中…），
    # 它的 ok 正好是"改动是否发生"，所以只有它才看 ok。
    if (
        name == SHELL_TOOL_NAME
        or artifact.get("ok")
        or artifact.get("partial")
    ):
        dirty = True
        run_dirty = True
        if name in _STALE_TOOLS:
            # 只有文件内容工具才置 file_dirty。shell 可能只改了缓存/测试产物，
            # 不能拿它当“源码已改”的证据；但它仍置 run_dirty，验证照跑。
            file_dirty = True
            stale_paths = _record_stale(
                name, args, artifact, stale_paths
            )
    if name == SHELL_TOOL_NAME:
        content += _SHELL_MUTATION_NOTE
    return dirty, run_dirty, file_dirty, stale_paths, content


def _delegate_result(
    ctx: _ToolDeps,
    call_id: str,
    name: str,
    args: dict[str, Any],
    delegate_messages: dict[str, ToolMessage],
    *,
    delegation_allowed: bool,
    on_explore_step: bool,
    delegate_calls: int,
    effective_max: int,
) -> ToolMessage:
    # 子智能体：由宿主执行，不走普通工具的 invoke 路径。
    # 已调度的调用直接取并发批次的结果；剩下的是未启用/超预算/内部异常。
    precomputed = delegate_messages.get(call_id)
    if precomputed is not None:
        return precomputed
    return _delegate_unavailable(
        call_id,
        name,
        args,
        delegate_runner=ctx.delegate_runner,
        delegation_allowed=delegation_allowed,
        on_explore_step=on_explore_step,
        delegate_calls=delegate_calls,
        effective_max=effective_max,
    )


async def _process_call(
    ctx: _ToolDeps,
    call: dict[str, Any],
    *,
    approvals: dict[str, str],
    state: AgentState,
    config: RunnableConfig,
    thread_id: str,
    delegate_messages: dict[str, ToolMessage],
    parallel_messages: dict[str, ToolMessage],
    delegation_allowed: bool,
    on_explore_step: bool,
    delegate_calls: int,
    effective_max: int,
    dirty: bool,
    run_dirty: bool,
    file_dirty: bool,
    stale_paths: list[str],
) -> tuple[ToolMessage, bool, bool, bool, list[str]]:
    name = str(call.get("name", ""))
    call_id = str(call.get("id", ""))
    args = dict(call.get("args", {}) or {})

    decision = approvals.get(call_id)
    if decision not in _EXECUTABLE:
        return (
            _denied_tool_message(call_id, name, args, decision),
            dirty,
            run_dirty,
            file_dirty,
            stale_paths,
        )

    if (
        name in CWD_INJECTED_TOOLS
        and args.get("cwd") is None
        and state.get("cwd")
    ):
        args["cwd"] = state["cwd"]

    precomputed = parallel_messages.get(call_id)
    if precomputed is not None:
        return precomputed, dirty, run_dirty, file_dirty, stale_paths

    if name == DELEGATE_EXPLORE:
        return (
            _delegate_result(
                ctx,
                call_id,
                name,
                args,
                delegate_messages,
                delegation_allowed=delegation_allowed,
                on_explore_step=on_explore_step,
                delegate_calls=delegate_calls,
                effective_max=effective_max,
            ),
            dirty,
            run_dirty,
            file_dirty,
            stale_paths,
        )

    tool = ctx.tool_map.get(name)
    if tool is None:
        return (
            ToolMessage(
                content=(
                    f"错误：不存在名为 {name} 的工具。"
                    f"可用工具：{sorted(ctx.tool_map)}"
                ),
                tool_call_id=call_id,
                name=name,
                artifact=None,
            ),
            dirty,
            run_dirty,
            file_dirty,
            stale_paths,
        )

    outcome = await _invoke(
        ctx, call_id, name, args, tool, config, thread_id
    )
    if outcome.force_dirty:
        dirty = True
        run_dirty = True
        # 未知结果发生在文件工具上时，保守地按“可能已改源码”处理。
        if name in _STALE_TOOLS:
            file_dirty = True
    if outcome.finalized:
        content = await _clip_tool_text(
            ctx, thread_id, call_id, name, outcome.content
        )
        artifact = outcome.artifact
        if isinstance(artifact, dict):
            content = pack(content, _model_artifact(artifact))
        return (
            ToolMessage(
                content=content,
                tool_call_id=call_id,
                name=name,
                artifact=artifact,
            ),
            dirty,
            run_dirty,
            file_dirty,
            stale_paths,
        )

    content, artifact = outcome.content, outcome.artifact
    content = await _clip_tool_text(
        ctx, thread_id, call_id, name, content
    )
    # 执行过的调用补上审批结果，供审计区分 auto 与 approved
    if isinstance(artifact, dict):
        artifact["decision"] = decision
        if _mutates_workspace(name, args):
            dirty, run_dirty, file_dirty, stale_paths, content = _track_mutation(
                name,
                args,
                artifact,
                content,
                dirty,
                run_dirty,
                file_dirty,
                stale_paths,
            )
        content = pack(content, _model_artifact(artifact))

    return (
        ToolMessage(
            content=content,
            tool_call_id=call_id,
            name=name,
            artifact=artifact,
        ),
        dirty,
        run_dirty,
        file_dirty,
        stale_paths,
    )


async def _run_tools(
    ctx: _ToolDeps, state: AgentState, config: RunnableConfig
) -> dict[str, Any]:
    thread_id = str(
        (((config or {}).get("configurable")) or {}).get("thread_id", "")
    )
    last = state["messages"][-1]
    calls = getattr(last, "tool_calls", None) or []
    approvals = state.get("approvals") or {}
    # 本步是否改过东西 —— 决定 verify 要不要跑
    dirty = bool(state.get("dirty"))
    # 整个任务是否改过东西 —— 只在收尾时用来阻止「零改动却声称完成」。
    # 必须与 dirty 分开：dirty 每步被 advance/planner 重置，存不住。
    run_dirty = bool(state.get("run_dirty"))
    # 是否通过文件内容工具真正改过源码。shell 只置 run_dirty，不能拿来证明
    # 源码已改（pytest/清缓存也会让 run_dirty 变真）。
    file_dirty = bool(state.get("file_dirty"))
    # 本次运行已改过的文件：一旦写入成功，历史里更早的 file_read 就过期了
    stale_paths = list(state.get("stale_paths") or [])
    # 任务级委派预算：planner 归零，这里递增
    delegate_calls = int(state.get("delegate_calls", 0))
    # 成本策略：按仓库规模给出的预算，以及「只有探索步能委派」的约束。
    delegation_allowed = bool(state.get("delegation_allowed", True))
    delegation_budget = int(
        state.get("delegation_budget", ctx.max_delegate_calls)
    )
    effective_max = min(int(ctx.max_delegate_calls), delegation_budget)
    on_explore_step = current_step_kind(state) == EXPLORE

    parent_request = last_human_text(state["messages"])
    cwd = str(state.get("cwd", ""))
    remaining = max(effective_max - delegate_calls, 0)
    # 委派与普通只读调用互不依赖，同时启动。两批内部各自受并发池约束，
    # 合并 await 只是去掉「先等完全部子智能体、再读文件」的空档。
    (
        delegate_result,
        parallel_messages,
    ) = await asyncio.gather(
        _schedule_delegates(
            ctx,
            calls,
            approvals,
            state,
            config,
            parent_request=parent_request,
            cwd=cwd,
            delegation_allowed=delegation_allowed,
            on_explore_step=on_explore_step,
            remaining=remaining,
        ),
        _schedule_read_only(
            ctx, calls, approvals, state, config, thread_id
        ),
    )
    delegate_messages, scheduled = delegate_result
    delegate_calls += scheduled

    results: list[ToolMessage] = []
    for call in calls:
        message, dirty, run_dirty, file_dirty, stale_paths = await _process_call(
            ctx,
            call,
            approvals=approvals,
            state=state,
            config=config,
            thread_id=thread_id,
            delegate_messages=delegate_messages,
            parallel_messages=parallel_messages,
            delegation_allowed=delegation_allowed,
            on_explore_step=on_explore_step,
            delegate_calls=delegate_calls,
            effective_max=effective_max,
            dirty=dirty,
            run_dirty=run_dirty,
            file_dirty=file_dirty,
            stale_paths=stale_paths,
        )
        results.append(message)

    # 审批结果是一次性的：用完即清，避免跨轮次误放行
    return {
        "messages": results,
        "approvals": {},
        "dirty": dirty,
        "run_dirty": run_dirty,
        "file_dirty": file_dirty,
        "delegate_calls": delegate_calls,
        "stale_paths": stale_paths,
    }


def make_tools_node(
    tools: list[BaseTool],
    *,
    delegate_runner: DelegateRunner | None = None,
    max_delegate_calls: int = 0,
    max_concurrent_agents: int = 1,
    max_concurrent_tools: int = 4,
    journal: ToolJournal | None = None,
    governor: ConcurrencyGovernor | None = None,
    artifact_writer: Callable[[str, str, str], str] | None = None,
) -> Callable[[AgentState, RunnableConfig], Awaitable[dict[str, Any]]]:
    ctx = _ToolDeps(
        tool_map={tool.name: tool for tool in tools},
        delegate_runner=delegate_runner,
        max_delegate_calls=max_delegate_calls,
        max_concurrent_agents=max_concurrent_agents,
        max_concurrent_tools=max_concurrent_tools,
        journal=journal,
        governor=governor,
        artifact_writer=artifact_writer,
    )

    async def run_tools(
        state: AgentState, config: RunnableConfig
    ) -> dict[str, Any]:
        return await _run_tools(ctx, state, config)

    return run_tools
