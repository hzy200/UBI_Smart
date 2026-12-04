"""approval_gate 节点：在执行工具之前决定「放行 / 询问 / 拒绝」。

它是唯一会产生 `interrupt()` 的地方 —— 图在这里挂起，把待批请求交给前端，
用户答复后由 `Command(resume=...)` 带着结果重新进入本节点。

注意：**节点被中断后恢复时会从头重跑**，所以这里除了 `interrupt()` 之外
必须保持纯函数（同样的 state 得到同样的结论），否则审批结果会对不上号。

命令分级与不变量
----------------
本节点按 `tool_level` 把调用分为 L0 只读、L1 低风险写、L2 变更、L3 危险，
再由 `SessionPolicy.decide_call` 决定 AUTO / ASK / DENY：

- L0 只读无条件放行（AUTO）；
- L1 低风险写由 `--write` 一次性授权后自动执行；
- L2 变更性需用户确认；
- **L3 始终确认，`-y`/approve 也不能放行**；未登记的工具按 L3 处理，
  这是刻意的 fail-closed，不要加默认值。

本节点只“决定”，不执行；真正拦住调用的是 `tools` 节点。call_id 缺失或重复时
无法安全配对审批结果，一律 DENIED。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from ubismart.graph.state import AgentState
from ubismart.sandbox.policy import APPROVED, ASK, DENIED, SessionPolicy
from ubismart.sandbox.policy import CommandLevel as _Level
from ubismart.sandbox.policy import classify as _classify
from ubismart.tools.code_intel import CODE_INTEL
from ubismart.tools.delegate import DELEGATE_EXPLORE
from ubismart.tools.deps import DEPS_INSTALL, DEPS_LIST
from ubismart.tools.documents import (
    DOCUMENT_EDIT,
    DOCUMENT_READ,
    PDF_PAGE_IMAGE,
)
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
from ubismart.tools.git import GIT_ADD, GIT_COMMIT, GIT_DIFF, GIT_LOG, GIT_STATUS
from ubismart.tools.host_exec import HOST_EXEC_TOOL_NAME
from ubismart.tools.knowledge import KNOWLEDGE_READ, KNOWLEDGE_SEARCH
from ubismart.tools.library import LIBRARY_SEARCH
from ubismart.tools.memory import MEMORY_SAVE, MEMORY_SEARCH
from ubismart.tools.report import REPORT_CHECK, REPORT_EXPORT, REPORT_READ
from ubismart.tools.search import FIND_FILES, SEARCH_CODE
from ubismart.tools.shell import SHELL_TOOL_NAME
from ubismart.tools.skills import SKILL_READ_TOOL
from ubismart.tools.symbols import SYMBOL_SEARCH
from ubismart.tools.testrun import RUN_TESTS_TOOL
from ubismart.tools.vision import IMAGE_INSPECT

# 只读工具：无条件放行。
# `delegate_explore` 也算只读：它只是把只读工具的执行挪进子智能体，
# 子智能体侧另有白名单断言（EXPLORE_TOOL_NAMES），不存在写路径。
_READ_TOOLS = frozenset(
    {
        READ_TOOL_NAME,
        DOCUMENT_READ,
        PDF_PAGE_IMAGE,
        IMAGE_INSPECT,
        REPORT_CHECK,
        REPORT_READ,
        GIT_STATUS,
        GIT_DIFF,
        GIT_LOG,
        DEPS_LIST,
        SEARCH_CODE,
        FIND_FILES,
        SYMBOL_SEARCH,
        CODE_INTEL,
        DELEGATE_EXPLORE,
        MEMORY_SEARCH,
        LIST_TOOL_NAME,
        KNOWLEDGE_READ,
        KNOWLEDGE_SEARCH,
        LIBRARY_SEARCH,
        SKILL_READ_TOOL,
    }
)

# 低风险写：由 --write 一次性授权，不逐条询问。
# 文件工具是受控路径（有 diff、有备份）；git add 只动索引，可 restore 撤销。
# memory_save 只改 `.agent/memory.md`，与 CLI `/remember` 同一份文件。
_WRITE_TOOLS = frozenset(
    {
        WRITE_TOOL_NAME,
        EDIT_TOOL_NAME,
        EDIT_MANY_TOOL_NAME,
        RESTORE_TOOL_NAME,
        MOVE_TOOL_NAME,
        COPY_TOOL_NAME,
        MKDIR_TOOL_NAME,
        GIT_ADD,
        MEMORY_SAVE,
        REPORT_EXPORT,
        DOCUMENT_EDIT,
    }
)

# 变更性：产生提交、改动依赖环境、执行项目代码，一律逐条询问。
# 注意自动 verify 不走这里 —— 它只跑命令文本由宿主写死的命令（见 nodes/verify.py）；
# manifest 派生出来的 `make test` / `npm test` 只留给走审批的 run_tests。
_MUTATE_TOOLS = frozenset(
    {GIT_COMMIT, DEPS_INSTALL, RUN_TESTS_TOOL, DELETE_TOOL_NAME}
)


def tool_level(
    name: str,
    args: dict[str, Any],
    read_deny_globs: str = "",
    *,
    security_profile: str = "local",
    lab_network: Any | None = None,
) -> _Level:
    """各工具对应的风险等级；新工具必须在这里登记，否则 fail-closed 按最危险处理。

    `read_deny_globs` 由会话策略传入，供 shell 命令识别配置追加的秘密 glob。
    `security_profile` 只影响少数工具：`memory_save` 会把内容注入后续所有
    会话，在不可信/生产环境里必须按变更性操作处理。
    """
    if name == SHELL_TOOL_NAME:
        return _classify(
            str(args.get("command", "")),
            read_deny_globs=read_deny_globs,
            lab_network=lab_network,
        ).level
    if name == MEMORY_SAVE and str(security_profile).strip().lower() in {
        "untrusted",
        "production",
        "ops",
    }:
        return _Level.MUTATE
    if name in _READ_TOOLS:
        return _Level.READ
    if name in _WRITE_TOOLS:
        return _Level.LOW_WRITE
    if name in _MUTATE_TOOLS:
        return _Level.MUTATE
    return _Level.DANGER  # 未登记的工具按最危险处理


def _describe(name: str, args: dict[str, Any]) -> str:
    """给审批弹窗/提示用的一行摘要。"""
    if name == SHELL_TOOL_NAME:
        return str(args.get("command", ""))
    if name == HOST_EXEC_TOOL_NAME:
        argv = args.get("argv") or []
        return (
            f"{args.get('toolchain', '')}: "
            + " ".join(str(item) for item in argv)
        )
    if name == GIT_COMMIT:
        return f"git commit -m {args.get('message', '')!r}"
    if name == DEPS_INSTALL:
        return f"安装依赖：{', '.join(args.get('packages') or [])}"
    if name == GIT_ADD:
        return f"git add {' '.join(args.get('paths') or [])}"
    if name == RUN_TESTS_TOOL:
        return "运行本项目的测试"
    if name == MEMORY_SAVE:
        return f"记住：{args.get('fact', '')}"
    if name == DELEGATE_EXPLORE:
        return f"探索：{args.get('goal', '')}"
    return str(args.get("path") or args.get("command") or name)


def make_approval_gate_node(
    policy: SessionPolicy,
) -> Callable[[AgentState, RunnableConfig], dict[str, Any]]:
    """构造 approval_gate 节点。

    参数 `policy` 提供每个调用的会话级决策（allow_rules、access_mode、
    秘密 glob 等）。返回一个同步节点函数：读最后一条消息的 `tool_calls`，
    写 `approvals`（call_id → AUTO/APPROVED/DENIED/DENY）。需要询问时通过
    `interrupt()` 挂起，恢复后从头重跑并按答复重新填结果。
    """

    def approval_gate(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        """图节点入口：逐个调用分级并给出审批结果。"""
        last = state["messages"][-1]
        calls = getattr(last, "tool_calls", None) or []

        # call_id 缺失或重复时，审批结果无法安全地配回具体调用（会串号）→
        # 一律拒绝，且不进入审批交互。这是 fail closed，不是可恢复的路径。
        call_ids = [str(call.get("id", "")) for call in calls]
        if len(call_ids) != len(set(call_ids)) or "" in call_ids:
            return {"approvals": {call_id: DENIED for call_id in call_ids}}

        approvals: dict[str, str] = {}
        pending: list[dict[str, Any]] = []

        for call in calls:
            name = str(call.get("name", ""))
            args = dict(call.get("args") or {})
            level = tool_level(
                name,
                args,
                policy.read_deny_globs,
                security_profile=policy.security_profile,
                lab_network=policy.lab_network,
            )
            decision = policy.decide_call(name, args, level)

            if decision == ASK:
                pending.append(
                    {
                        "call_id": str(call.get("id", "")),
                        "tool": name,
                        "command": _describe(name, args),
                        "reason": str(args.get("reason", "")),
                        "level": level.label,
                        "level_int": int(level),
                        "plan_version": int(
                            state.get("plan_version", 0) or 0
                        ),
                    }
                )
            else:
                approvals[str(call.get("id", ""))] = decision

        if not pending:
            return {"approvals": approvals}

        answers = interrupt({"requests": pending})
        if not isinstance(answers, dict):
            # 前端给了无法理解的答复 → 一律拒绝（fail closed）
            answers = {}

        for request in pending:
            granted = bool(answers.get(request["call_id"]))
            approvals[request["call_id"]] = APPROVED if granted else DENIED

        return {"approvals": approvals}

    return approval_gate
