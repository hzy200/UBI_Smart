"""审批关卡：决策逻辑 + 图级中断/恢复。

图级测试用真实的 StateGraph 跑 —— `interrupt()` 只能在图运行上下文里工作，
直接调节点函数验证不了挂起与恢复。
"""

from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from ubismart.graph.nodes.approve import make_approval_gate_node, tool_level
from ubismart.graph.nodes.tools import make_tools_node
from ubismart.graph.routing import APPROVE, TOOLS
from ubismart.graph.state import AgentState
from ubismart.sandbox.policy import (
    APPROVAL_APPROVE,
    APPROVAL_ASK,
    APPROVAL_DENY,
    ASK,
    AUTO,
    DENY,
    CommandLevel,
    SessionPolicy,
    classify,
    parse_allow_rules,
)
from ubismart.tools.artifacts import ShellArtifact, pack

pytestmark = pytest.mark.regression

CONFIG = {"configurable": {"thread_id": "t1"}}


def _run(coro) -> None:
    """同步运行一个协程，供图级用例复用。"""
    asyncio.run(coro)


# ---------------- SessionPolicy ----------------

@pytest.mark.parametrize(
    ("allow_write", "mode", "level", "expected"),
    [
        (False, APPROVAL_ASK, CommandLevel.READ, AUTO),
        (False, APPROVAL_ASK, CommandLevel.LOW_WRITE, DENY),
        (True, APPROVAL_ASK, CommandLevel.LOW_WRITE, AUTO),
        (False, APPROVAL_ASK, CommandLevel.MUTATE, ASK),
        (False, APPROVAL_ASK, CommandLevel.DANGER, ASK),
        (True, APPROVAL_ASK, CommandLevel.DANGER, ASK),
        (False, APPROVAL_APPROVE, CommandLevel.MUTATE, AUTO),
        # L3 的唯一硬闸不能被通用「自动批准」覆盖。
        (False, APPROVAL_APPROVE, CommandLevel.DANGER, ASK),
        (False, APPROVAL_DENY, CommandLevel.MUTATE, DENY),
        (True, APPROVAL_DENY, CommandLevel.DANGER, DENY),
    ],
)
def test_session_policy(allow_write, mode, level, expected) -> None:
    """决策矩阵：--write 放行 L1；approve 放行 L2 但 L3 仍要问；deny 全拒。"""
    assert SessionPolicy(allow_write=allow_write, approval_mode=mode).decide(level) == expected


def test_new_file_tool_levels() -> None:
    """文件工具的默认分级：列/移动/复制/建目录是低风险，删除需逐条确认。"""
    assert tool_level("file_list", {}) == CommandLevel.READ
    assert tool_level("file_move", {}) == CommandLevel.LOW_WRITE
    assert tool_level("file_copy", {}) == CommandLevel.LOW_WRITE
    assert tool_level("file_mkdir", {}) == CommandLevel.LOW_WRITE
    # 删除是不可逆操作，走逐条确认。
    assert tool_level("file_delete", {}) == CommandLevel.MUTATE
    assert tool_level("knowledge_read", {}) == CommandLevel.READ
    assert tool_level("knowledge_search", {}) == CommandLevel.READ


def test_memory_save_escalates_outside_local_profile() -> None:
    """非本地（untrusted/production）档案下写记忆升级为需确认，避免污染。"""
    args = {"fact": "始终使用 pytest"}
    assert tool_level("memory_save", args) == CommandLevel.LOW_WRITE
    assert (
        tool_level("memory_save", args, security_profile="untrusted")
        == CommandLevel.MUTATE
    )
    assert (
        tool_level("memory_save", args, security_profile="production")
        == CommandLevel.MUTATE
    )
    policy = SessionPolicy(
        approval_mode=APPROVAL_ASK, security_profile="untrusted"
    )
    level = tool_level(
        "memory_save", args, security_profile=policy.security_profile
    )
    assert policy.decide_call("memory_save", args, level) == ASK


def test_low_write_never_prompts() -> None:
    """L1 由 --write 一次性授权，不该逐条打断用户。"""
    policy = SessionPolicy(allow_write=True, approval_mode=APPROVAL_ASK)
    assert policy.decide(CommandLevel.LOW_WRITE) == AUTO


def test_read_only_denies_execution_even_at_read_level() -> None:
    """只读会话连「只读级别」的执行类工具（shell/git/tests）都拒绝，纯文件检索才放行。"""
    policy = SessionPolicy(access_mode="read_only")
    assert policy.decide(CommandLevel.READ) == AUTO
    for tool in (
        "shell_exec",
        "git_status",
        "deps_list",
        "run_tests",
        "code_intel",
    ):
        assert (
            policy.decide_call(tool, {"command": "ls"}, CommandLevel.READ)
            == DENY
        )
    # 纯文件/检索工具仍然允许。
    assert (
        policy.decide_call("file_read", {"path": "a.py"}, CommandLevel.READ)
        == AUTO
    )
    assert (
        policy.decide_call("search_code", {"query": "x"}, CommandLevel.READ)
        == AUTO
    )


def test_read_only_never_asks_for_writes() -> None:
    """只读优先级高于 --write：写操作直接拒绝而不是询问。"""
    policy = SessionPolicy(access_mode="read_only", allow_write=True)
    assert policy.decide(CommandLevel.LOW_WRITE) == DENY
    assert policy.decide(CommandLevel.MUTATE) == DENY
    assert policy.decide(CommandLevel.DANGER) == DENY


@pytest.mark.parametrize(
    ("access_mode", "level", "expected"),
    [
        ("write_ask", CommandLevel.LOW_WRITE, ASK),
        ("write_ask", CommandLevel.MUTATE, ASK),
        ("write_ask", CommandLevel.DANGER, ASK),
        ("write_auto", CommandLevel.LOW_WRITE, AUTO),
        ("write_auto", CommandLevel.MUTATE, ASK),
        ("write_auto", CommandLevel.DANGER, ASK),
    ],
)
def test_write_modes(access_mode, level, expected) -> None:
    """write_ask 逐条确认；write_auto 自动放行 L1，L2/L3 仍询问。"""
    policy = SessionPolicy(access_mode=access_mode, allow_write=True)
    assert policy.decide(level) == expected


def test_deny_overrides_write_auto() -> None:
    """显式 deny 模式压过 write_auto：写操作一律拒绝而非自动放行。"""
    policy = SessionPolicy(
        access_mode="write_auto",
        allow_write=True,
        approval_mode=APPROVAL_DENY,
    )
    assert policy.decide(CommandLevel.LOW_WRITE) == DENY
    assert policy.decide(CommandLevel.MUTATE) == DENY


@pytest.mark.parametrize(
    "command",
    [
        "cat .env",
        "cat ~/.ssh/id_rsa",
        "cat /etc/shadow",
        "grep -rn password .",
        "cat $HOME/.aws/credentials",
    ],
)
def test_approve_mode_still_asks_for_secret_reads(command: str) -> None:
    """`approve` 模式自动放行 L2 —— 秘密文件读取因此必须落在 L3。

    这是历史上真实存在的绕过：升级只到 L2 时，`cat .env` 在 approve 模式下
    无人确认就执行了。
    """
    policy = SessionPolicy(approval_mode=APPROVAL_APPROVE, allow_write=True)
    assert policy.decide(classify(command).level) == ASK


def test_allow_rule_matches_only_the_configured_call() -> None:
    """allow 规则按工具名+命令前缀精确匹配，不匹配的调用仍询问。"""
    policy = SessionPolicy(
        approval_mode=APPROVAL_ASK,
        allow_rules=parse_allow_rules("shell_exec:git status*"),
    )

    assert (
        policy.decide_call(
            "shell_exec", {"command": "git status --short"}, CommandLevel.MUTATE
        )
        == AUTO
    )
    assert (
        policy.decide_call(
            "shell_exec", {"command": "git push"}, CommandLevel.MUTATE
        )
        == ASK
    )


def test_allow_rule_does_not_bypass_danger_or_deny_mode() -> None:
    """allow 规则不能放行 L3，也不能绕过 deny 模式。"""
    rules = parse_allow_rules("shell_exec:*")
    ask_policy = SessionPolicy(approval_mode=APPROVAL_ASK, allow_rules=rules)
    deny_policy = SessionPolicy(approval_mode=APPROVAL_DENY, allow_rules=rules)

    assert (
        ask_policy.decide_call(
            "shell_exec", {"command": "rm -rf /"}, CommandLevel.DANGER
        )
        == ASK
    )
    assert (
        deny_policy.decide_call(
            "shell_exec", {"command": "git status"}, CommandLevel.MUTATE
        )
        == DENY
    )


# ---------------- tool_level ----------------

def test_shell_level_comes_from_command() -> None:
    """shell_exec 的级别由命令内容决定，而非工具名固定。"""
    assert tool_level("shell_exec", {"command": "ls"}) is CommandLevel.READ
    assert tool_level("shell_exec", {"command": "git commit -m x"}) is CommandLevel.MUTATE
    assert tool_level("shell_exec", {"command": "rm -rf /"}) is CommandLevel.DANGER


def test_file_tools_are_governed_by_write_flag() -> None:
    """文件工具是受控路径（有 diff、有备份），不逐条询问。"""
    assert tool_level("file_read", {"path": "a"}) is CommandLevel.READ
    assert tool_level("file_write", {"path": "a"}) is CommandLevel.LOW_WRITE
    assert tool_level("file_edit", {"path": "a"}) is CommandLevel.LOW_WRITE


def test_symbol_search_is_read_only() -> None:
    """符号检索不产生副作用，归为只读级别。"""
    assert (
        tool_level("symbol_search", {"query": "DiscountService"})
        is CommandLevel.READ
    )


def test_code_intel_is_read_only() -> None:
    """代码智能查询（定义/引用/诊断）本就只读，归为只读级别。"""
    assert (
        tool_level(
            "code_intel", {"action": "definition", "path": "app.py"}
        )
        is CommandLevel.READ
    )


def test_unregistered_tool_fails_closed() -> None:
    """未登记工具按最高风险处理（fail-closed），避免新工具悄悄绕过审批。"""
    assert tool_level("some_new_tool", {}) is CommandLevel.DANGER


# ---------------- 图级：中断与恢复 ----------------

class _RecordingTool:
    """记录 invoke 参数并返回成功 shell 产物的假工具。"""

    def __init__(self, name: str = "shell_exec") -> None:
        """保存工具名并初始化调用记录。"""
        self.name = name
        self.invocations: list[dict] = []

    def invoke(self, args, config=None):  # noqa: ANN001
        """记录本次参数并返回成功产物。"""
        self.invocations.append(dict(args))
        return pack("done", ShellArtifact(command=str(args.get("command", "")), ok=True))


def _act_stub(state: AgentState) -> dict:
    """产出固定 L2 shell 调用的 act 桩。"""
    call = {
        "name": "shell_exec",
        "args": {"command": "pip install requests", "reason": "装依赖"},
        "id": "c1",
    }
    return {"messages": [AIMessage(content="", tool_calls=[call])]}


def _gate_graph(policy: SessionPolicy, tool: _RecordingTool):
    """搭建 act→审批→tools 的最小图并编译。"""
    graph = StateGraph(AgentState)
    graph.add_node("act", _act_stub)
    graph.add_node(APPROVE, make_approval_gate_node(policy))
    graph.add_node(TOOLS, make_tools_node([tool]))
    graph.add_edge(START, "act")
    graph.add_edge("act", APPROVE)
    graph.add_edge(APPROVE, TOOLS)
    graph.add_edge(TOOLS, END)
    return graph.compile(checkpointer=MemorySaver())


def _initial() -> dict:
    """构造一轮初始消息与空审批表。"""
    return {"messages": [HumanMessage(content="装个包")], "approvals": {}}


def test_l2_command_suspends_the_graph() -> None:
    """L2 命令在 ask 模式下挂起图，产出 interrupt 请求且挂起期间不执行工具。"""
    async def scenario() -> None:
        """运行图并断言挂起请求字段，工具尚未执行。"""
        tool = _RecordingTool()
        app = _gate_graph(SessionPolicy(approval_mode=APPROVAL_ASK), tool)

        result = await app.ainvoke(_initial(), CONFIG)

        assert "__interrupt__" in result
        request = result["__interrupt__"][0].value["requests"][0]
        assert request["call_id"] == "c1"
        assert request["command"] == "pip install requests"
        assert request["level"] == "L2 变更性"
        # 挂起期间绝不能执行
        assert tool.invocations == []

    _run(scenario())


def test_approving_resumes_and_executes() -> None:
    """审批通过后恢复运行并真正执行工具，参数原样传入。"""
    async def scenario() -> None:
        """恢复审批后断言工具执行且参数原样。"""
        tool = _RecordingTool()
        app = _gate_graph(SessionPolicy(approval_mode=APPROVAL_ASK), tool)

        await app.ainvoke(_initial(), CONFIG)
        await app.ainvoke(Command(resume={"c1": True}), CONFIG)

        assert tool.invocations == [{"command": "pip install requests", "reason": "装依赖"}]

    _run(scenario())


def test_denying_resumes_without_executing() -> None:
    """审批被拒后恢复运行但不执行，工具消息标注 decision=denied。"""
    async def scenario() -> None:
        """拒绝恢复后断言未执行且工具消息标为 denied。"""
        tool = _RecordingTool()
        app = _gate_graph(SessionPolicy(approval_mode=APPROVAL_ASK), tool)

        await app.ainvoke(_initial(), CONFIG)
        result = await app.ainvoke(Command(resume={"c1": False}), CONFIG)

        assert tool.invocations == []
        message = result["messages"][-1]
        assert "用户拒绝了这条命令" in message.content
        assert message.artifact["decision"] == "denied"

    _run(scenario())


def test_missing_answer_in_resume_denies() -> None:
    """恢复载荷里缺少对应 call_id 的答复时按拒绝处理，工具不执行。"""
    async def scenario() -> None:
        """恢复载荷缺 c1 答复后断言工具未执行。"""
        tool = _RecordingTool()
        app = _gate_graph(SessionPolicy(approval_mode=APPROVAL_ASK), tool)

        await app.ainvoke(_initial(), CONFIG)
        await app.ainvoke(Command(resume={}), CONFIG)  # 没给 c1 的答复

        assert tool.invocations == []

    _run(scenario())


def test_garbage_resume_payload_denies() -> None:
    """前端给了无法理解的答复时 fail closed。"""

    async def scenario() -> None:
        """恢复载荷不是字典时断言工具未执行。"""
        tool = _RecordingTool()
        app = _gate_graph(SessionPolicy(approval_mode=APPROVAL_ASK), tool)

        await app.ainvoke(_initial(), CONFIG)
        await app.ainvoke(Command(resume="definitely-not-a-dict"), CONFIG)

        assert tool.invocations == []

    _run(scenario())


def test_read_only_command_does_not_suspend() -> None:
    """只读命令不产生中断，直接进入工具节点执行。"""
    async def scenario() -> None:
        """用只读命令图断言不挂起且工具执行。"""
        tool = _RecordingTool()
        app = _gate_graph(SessionPolicy(approval_mode=APPROVAL_ASK), tool)

        def read_stub(state: AgentState) -> dict:
            """产出固定只读 shell 调用的 act 桩。"""
            call = {"name": "shell_exec", "args": {"command": "ls -la"}, "id": "c9"}
            return {"messages": [AIMessage(content="", tool_calls=[call])]}

        graph = StateGraph(AgentState)
        graph.add_node("act", read_stub)
        graph.add_node(APPROVE, make_approval_gate_node(SessionPolicy()))
        graph.add_node(TOOLS, make_tools_node([tool]))
        graph.add_edge(START, "act")
        graph.add_edge("act", APPROVE)
        graph.add_edge(APPROVE, TOOLS)
        graph.add_edge(TOOLS, END)
        app = graph.compile(checkpointer=MemorySaver())

        result = await app.ainvoke(_initial(), CONFIG)

        assert "__interrupt__" not in result
        assert tool.invocations == [{"command": "ls -la"}]

    _run(scenario())


def test_approve_mode_skips_the_prompt() -> None:
    """approve 模式对 L2 命令不再挂起询问，直接执行。"""
    async def scenario() -> None:
        """approve 模式下断言不挂起且工具执行。"""
        tool = _RecordingTool()
        app = _gate_graph(SessionPolicy(approval_mode=APPROVAL_APPROVE), tool)

        result = await app.ainvoke(_initial(), CONFIG)

        assert "__interrupt__" not in result
        assert tool.invocations == [{"command": "pip install requests", "reason": "装依赖"}]

    _run(scenario())


def test_deny_mode_blocks_without_prompting() -> None:
    """deny 模式既不挂起也不执行，直接以策略拒绝回给模型。"""
    async def scenario() -> None:
        """deny 模式下断言不挂起、不执行并返回策略拒绝。"""
        tool = _RecordingTool()
        app = _gate_graph(SessionPolicy(approval_mode=APPROVAL_DENY), tool)

        result = await app.ainvoke(_initial(), CONFIG)

        assert "__interrupt__" not in result
        assert tool.invocations == []
        assert "被会话策略拒绝" in result["messages"][-1].content

    _run(scenario())


def test_approvals_do_not_leak_into_next_round() -> None:
    """审批结果用后即清，第二轮不能靠上一轮的批准蒙混过关。"""

    async def scenario() -> None:
        """两轮执行断言第二轮仍挂起且调用次数未增。"""
        tool = _RecordingTool()
        app = _gate_graph(SessionPolicy(approval_mode=APPROVAL_ASK), tool)

        await app.ainvoke(_initial(), CONFIG)
        await app.ainvoke(Command(resume={"c1": True}), CONFIG)
        assert len(tool.invocations) == 1

        # 再跑一轮，仍应挂起而不是直接执行
        result = await app.ainvoke(_initial(), CONFIG)
        assert "__interrupt__" in result
        assert len(tool.invocations) == 1

    _run(scenario())


@pytest.mark.parametrize(
    "tool_calls",
    [
        [{"name": "shell_exec", "args": {"command": "pip install requests"}, "id": ""}],  # 空 id
        [  # 两个调用共用同一个 id
            {"name": "shell_exec", "args": {"command": "pip install a"}, "id": "dup"},
            {"name": "shell_exec", "args": {"command": "pip install b"}, "id": "dup"},
        ],
    ],
)
def test_empty_or_duplicate_call_id_fails_closed(tool_calls: list[dict]) -> None:
    """id 为空或重复时审批结果无法配对，必须整批拒绝且不进入交互。"""

    async def scenario() -> None:
        """运行图断言不挂起、不执行并整批拒绝。"""
        tool = _RecordingTool()

        def act_stub(state: AgentState) -> dict:
            """产出参数化的工具调用 act 桩。"""
            return {"messages": [AIMessage(content="", tool_calls=tool_calls)]}

        graph = StateGraph(AgentState)
        graph.add_node("act", act_stub)
        graph.add_node(APPROVE, make_approval_gate_node(SessionPolicy(approval_mode=APPROVAL_ASK)))
        graph.add_node(TOOLS, make_tools_node([tool]))
        graph.add_edge(START, "act")
        graph.add_edge("act", APPROVE)
        graph.add_edge(APPROVE, TOOLS)
        graph.add_edge(TOOLS, END)
        app = graph.compile(checkpointer=MemorySaver())

        result = await app.ainvoke(_initial(), CONFIG)

        assert "__interrupt__" not in result  # 不该挂起等一个配不上号的答复
        assert tool.invocations == []
        assert result["messages"][-1].artifact["decision"] == "denied"

    _run(scenario())


def test_describe_covers_all_mutating_tools() -> None:
    """审批提示文案覆盖各变更工具，缺省时退回工具名。"""
    from ubismart.graph.nodes.approve import _describe
    from ubismart.tools.delegate import DELEGATE_EXPLORE
    from ubismart.tools.deps import DEPS_INSTALL
    from ubismart.tools.git import GIT_ADD, GIT_COMMIT
    from ubismart.tools.host_exec import HOST_EXEC_TOOL_NAME
    from ubismart.tools.memory import MEMORY_SAVE
    from ubismart.tools.shell import SHELL_TOOL_NAME
    from ubismart.tools.testrun import RUN_TESTS_TOOL

    assert _describe(SHELL_TOOL_NAME, {"command": "rm -rf build"}) == "rm -rf build"
    assert _describe(
        HOST_EXEC_TOOL_NAME, {"toolchain": "node", "argv": ["npm", "test"]}
    ) == "node: npm test"
    assert _describe(GIT_COMMIT, {"message": "fix"}) == "git commit -m 'fix'"
    assert _describe(DEPS_INSTALL, {"packages": ["pytest", "ruff"]}) == (
        "安装依赖：pytest, ruff"
    )
    assert _describe(GIT_ADD, {"paths": ["a.py", "b.py"]}) == "git add a.py b.py"
    assert _describe(RUN_TESTS_TOOL, {}) == "运行本项目的测试"
    assert _describe(MEMORY_SAVE, {"fact": "记得喝水"}) == "记住：记得喝水"
    assert _describe(DELEGATE_EXPLORE, {"goal": "找入口"}) == "探索：找入口"
    assert _describe("file_write", {"path": "src/a.py"}) == "src/a.py"
    assert _describe("unknown", {}) == "unknown"
