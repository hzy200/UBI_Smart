"""图节点 ↔ 事件翻译的覆盖约束。

runtime 把图节点的更新翻译成领域事件，分发写在
`EventMapMixin._NODE_HANDLERS` 表与 `_update_events` 的前缀分支里
（`steering*` 共用一套）。漏翻译既不会报错、
也不会有测试失败 —— 只是前端时间线上少一行。这个约束用 AST 从实现里抽出
**真正登记过**的节点名，与 `build_graph` 编译出的真实节点集比对，把"静默
漏翻译"变成一次断言失败。

为什么抽源码而不是维护一份常量：常量会与分发表漂移，而 AST 读的是实现本身。
反方向（有分支但节点已改名）由第二个用例守着。
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import MemorySaver

from ubismart.config import Settings
from ubismart.graph.build import build_graph
from ubismart.runtime.event_map import EventMapMixin
from ubismart.runtime.stream import StreamMixin
from ubismart.sandbox.local_exec import LocalLinuxSandbox
from ubismart.sandbox.wsl_exec import ExecResult, WslSandbox

# 建图时检索工具要探测 rg。给固定应答，让本用例不依赖真实 WSL
# （它是一条约 200ms 的结构约束，不该被沙箱拖成集成测试）。
_FAKE_PROBE = ExecResult(
    command="command -v rg", exit_code=0, stdout="/usr/bin/rg", stderr="", duration_ms=0
)

# 刻意不产事件的节点。**有意的沉默必须显式登记并写明理由**，
# 否则新增节点被漏翻译时，这个测试就不会响。
SILENT_NODES = {
    # 审批决定本身不是给用户看的结果：需要确认时走 __interrupt__ → ApprovalRequested，
    # 放行/拒绝则由 tools 节点执行后产出 ToolCallFinished。它只往 state 写 approvals。
    "approval_gate",
    # 子图包装节点本身不直接产生事件；内层 survey/select_plan/scheduler/
    # fan_in 的更新由 `subgraphs=True` 上报，另有子图事件测试覆盖。
    "orchestrator",
    # --plan-only 的收尾节点只把 run_status 置为 finished；计划本身
    # 已由 planner 产出 PlanCreated，无需额外事件。
    "plan_preview",
    # RFC-0008 的修复准备节点只改 state（清任务图、递增轮数）；随后进入
    # orchestrator 子图，用户看到的是 WorkflowSelected / worker 事件。
    "orchestrator_fix",
    # 计划级零写入护栏只往 state 补一个内部 implement 步，不产生独立事件；
    # 后续 act/tools 的工具事件会体现实际动作。
    "ensure_write",
}

# 子图内部节点：运行时通过 subgraphs=True 看到它们，但父图拓扑里只有
# orchestrator 一个节点。反向约束必须把它们算作“真实存在”。
_ORCHESTRATOR_INNER_NODES = {
    "survey",
    "select_workflow",
    "plan_tasks",
    "steering_plan",
    "write_gate",
    "scheduler",
    "steering_dispatch",
    "synthesize",
}

_META_NODES = {"__start__", "__end__"}


@pytest.fixture
def real_graph(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """真实编译的图，只有沙箱探测被替换掉。"""
    monkeypatch.setattr(
        WslSandbox,
        "_exec",
        lambda self, script, *, wall, command="", **kwargs: _FAKE_PROBE,
    )
    monkeypatch.setattr(
        LocalLinuxSandbox,
        "run",
        lambda self, command, **kwargs: _FAKE_PROBE,
    )
    workspace = tmp_path / "agent-eval"
    workspace.mkdir()
    settings = Settings(
        _env_file=None,
        deepseek_api_key="x",
        wsl_workspace=str(workspace),
    )
    return build_graph(settings, checkpointer=MemorySaver())


def _graph_nodes(graph) -> set[str]:
    """返回图中排除元节点后的业务节点名集合。"""
    return set(graph.get_graph().nodes) - _META_NODES


def _table_keys() -> set[str]:
    """从 `EventMapMixin._NODE_HANDLERS` 的字面量里取节点名。"""
    source = textwrap.dedent(inspect.getsource(EventMapMixin))
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        value: ast.expr | None = None
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            value = node.value
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            value = node.value
            targets = [node.target]
        if not isinstance(value, ast.Dict):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "_NODE_HANDLERS"
            for target in targets
        ):
            continue
        for key in value.keys:
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                names.add(key.value)
    return names


def _translated_nodes() -> tuple[set[str], set[str]]:
    """分发表登记的节点名，以及 `node.startswith(...)` 前缀。

    Phase 3D 有四个 steering 节点共用一套翻译，用前缀分支避免复制四遍；
    测试必须能识别这种写法，否则会误报它们"没有翻译"。
    """
    names = _table_keys()
    prefixes: set[str] = set()
    for method in (StreamMixin._stream, EventMapMixin._update_events):
        source = textwrap.dedent(inspect.getsource(method))
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Compare):
                if not (isinstance(node.left, ast.Name) and node.left.id == "node"):
                    continue
                for op, comparator in zip(node.ops, node.comparators, strict=True):
                    if (
                        isinstance(op, ast.Eq)
                        and isinstance(comparator, ast.Constant)
                        and isinstance(comparator.value, str)
                    ):
                        names.add(comparator.value)
                    elif isinstance(op, ast.In) and isinstance(
                        comparator, (ast.Set, ast.Tuple, ast.List)
                    ):
                        for element in comparator.elts:
                            if (
                                isinstance(element, ast.Constant)
                                and isinstance(element.value, str)
                            ):
                                names.add(element.value)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "startswith"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "node"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                prefixes.add(node.args[0].value)
    return names, prefixes


def _is_translated(node: str, names: set[str], prefixes: set[str]) -> bool:
    """节点是否被直接登记，或被某个 `node.startswith(prefix)` 前缀分支覆盖。"""
    return node in names or any(node.startswith(prefix) for prefix in prefixes)


def test_every_graph_node_is_translated_or_declared_silent(real_graph) -> None:
    """每个真实图节点要么有事件翻译，要么在 SILENT_NODES 里被显式豁免。

    未翻译集合必须与豁免集合完全相等：新增节点漏翻译或豁免项过期都会让
    这条断言失败，从而把「前端时间线静默少一行」变成可见的测试失败。
    """
    nodes = _graph_nodes(real_graph)
    names, prefixes = _translated_nodes()
    untranslated = {node for node in nodes if not _is_translated(node, names, prefixes)}
    assert untranslated == SILENT_NODES, (
        f"这些图节点没有对应的事件翻译：{sorted(untranslated - SILENT_NODES)}。"
        f"要么在 runtime/event_map.py 的 _NODE_HANDLERS 里登记，"
        f"要么在 SILENT_NODES 里登记并写明"
        f"为什么它对用户不可见。"
    )


def test_no_translation_branch_for_a_missing_node(real_graph) -> None:
    """反向约束：翻译分支必须对应真实节点，防止节点改名后留下死分支。"""
    nodes = _graph_nodes(real_graph) | _ORCHESTRATOR_INNER_NODES
    names, prefixes = _translated_nodes()
    dead = {name for name in names if name not in nodes}
    assert not dead, f"这些翻译分支对应的节点已不存在：{sorted(dead)}"
    for prefix in prefixes:
        assert any(node.startswith(prefix) for node in nodes), (
            f"前缀翻译分支 {prefix!r} 没有匹配任何真实节点"
        )


def test_the_constraint_is_not_vacuous(real_graph) -> None:
    """防止约束退化成空转：两边都必须非空且规模合理。"""
    assert len(_graph_nodes(real_graph)) >= 8, "图节点太少，约束失去意义"
    names, prefixes = _translated_nodes()
    assert len(names) >= 7, "没有抽到任何翻译分支，AST 提取可能失效"
    assert prefixes, "没有抽到 startswith 分支"


def _edges(real_graph) -> set[tuple[str, str]]:
    """编译后图的 (source, target) 边集合，用于按拓扑断言接线。"""
    return {(edge.source, edge.target) for edge in real_graph.get_graph().edges}


def test_review_sits_between_verify_and_advance(real_graph) -> None:
    """两道质量关是**串联**的：验证通过才轮到审查，审查通过才步进。

    按拓扑断言而不是按行为断言：这里要挡的是「接线接错位置」，而节点各自的
    单测对此无能为力 —— 每个节点都是对的，错的只是它们之间的连线。
    """
    edges = _edges(real_graph)

    assert ("verify", "review") in edges
    assert ("review", "advance") in edges
    # 审查阻断与验证失败走**同一条**出口，不是各修各的
    assert ("review", "repair") in edges
    assert ("review", "replan") in edges
    # 反向：审查不能排到步进之后 —— 那会去审"下一步"的改动
    assert ("advance", "review") not in edges
    # 也不能绕开审查直接步进
    assert ("verify", "advance") not in edges


def test_act_tools_loop_goes_through_the_cancel_checkpoint(real_graph) -> None:
    """act/tools 的每一段都必须经过 steering_cancel。

    否则 direct 模式下一步内部循环多轮工具时，/cancel 只能等整步结束；
    反向断言防止有人把某条边接回旧拓扑，绕过检查点。
    """
    edges = _edges(real_graph)

    assert ("act", "steering_cancel") in edges
    assert ("tools", "steering_cancel") in edges
    assert ("steering_cancel", "approval_gate") in edges
    assert ("steering_cancel", "verify") in edges
    assert ("steering_cancel", "act") in edges
    assert ("steering_cancel", "steering_final") in edges
    # 不能再有绕过检查点的直连
    assert ("act", "approval_gate") not in edges
    assert ("act", "verify") not in edges
    assert ("tools", "act") not in edges
