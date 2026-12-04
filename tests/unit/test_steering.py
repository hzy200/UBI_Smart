"""Phase 3D：steering 队列、节点与编排器取消。

这些用例不碰 WSL、不调模型：节点是纯函数，暂停用 LangGraph 的 MemorySaver
走真实的 interrupt/resume 语义。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from ubismart.config import Settings
from ubismart.graph.nodes.steering import (
    make_steering_cancel_node,
    make_steering_dispatch_node,
    make_steering_final_node,
    make_steering_plan_node,
    make_steering_step_node,
)
from ubismart.graph.routing import (
    ACT,
    APPROVE,
    STEERING_FINAL,
    SYNTHESIZE,
    VERIFY,
    route_after_steering_cancel,
    route_after_steering_plan,
    route_after_synthesize,
)
from ubismart.graph.state import AgentState
from ubismart.orchestrator.contracts import TaskGraph, TaskSpec, WorkerResult
from ubismart.orchestrator.nodes import make_dispatch_node, make_plan_tasks_node
from ubismart.sandbox.wsl_exec import ExecResult
from ubismart.session.steering import SteeringCommand, SteeringController


def _settings(**overrides: Any) -> Settings:
    """构造禁用 .env 的配置对象，可传入任意覆盖字段。"""
    return Settings(_env_file=None, **overrides)


def _invoke(node, state, config=None):
    """节点已改为 async（文件 IO 下放到线程池），单测用 asyncio.run 驱动。"""
    return asyncio.run(node(state, config))


def _state(**overrides: Any) -> dict[str, Any]:
    """构造带默认编排任务的最小状态字典，可覆盖任意字段。"""
    state: dict[str, Any] = {
        "messages": [HumanMessage(content="做事")],
        "execution_mode": "orchestrated",
        "tasks": [{"id": "t1", "role": "explore", "goal": "定位", "depends_on": []}],
        "task_status": {"t1": "pending"},
        "plan": [],
        "plan_kinds": [],
        "steering_replans": 0,
        "task_attempts": {},
        "worker_results": [],
        "orchestrator_round": 0,
    }
    state.update(overrides)
    return state


def _run(coro: Any) -> Any:
    """同步驱动协程，便于在普通测试里运行 async 节点。"""
    return asyncio.run(coro)


# --------------------------------------------------------------------------
# Controller
# --------------------------------------------------------------------------

def test_controller_consume_and_requeue_preserve_order() -> None:
    """consume 依序取出全部命令并清空；requeue 会把命令重新排回队首。"""
    controller = SteeringController()
    first = SteeringCommand("add", text="甲")
    second = SteeringCommand("replan")
    controller.submit("t", first)
    controller.submit("t", second)

    assert controller.peek("t") == [first, second]
    assert controller.cancel_requested("t") is False

    controller.requeue("t", [first])
    assert controller.consume("t") == [first, first, second]
    assert controller.consume("t") == []


def test_controller_cancel_is_non_destructive() -> None:
    """cancel_requested 只读地报告取消请求，多次查询一致且不清空队列。"""
    controller = SteeringController()
    controller.submit("t", SteeringCommand("cancel"))

    assert controller.cancel_requested("t") is True
    assert controller.cancel_requested("t") is True
    assert len(controller.peek("t")) == 1


def test_two_controllers_merge_commands_on_the_same_thread(tmp_path) -> None:
    """两个进程（两个 controller）先后提交，不能后写覆盖先写。"""
    first = SteeringController(tmp_path)
    second = SteeringController(tmp_path)

    first.submit("t", SteeringCommand("add", text="甲"))
    second.submit("t", SteeringCommand("add", text="乙"))

    commands = first.consume("t")
    assert [command.text for command in commands] == ["甲", "乙"]


def test_concurrent_submits_do_not_lose_commands(tmp_path) -> None:
    """两个线程经屏障同时提交，文件锁保证两条命令都不丢失。"""
    import threading

    first = SteeringController(tmp_path)
    second = SteeringController(tmp_path)
    barrier = threading.Barrier(2)

    def submit(controller: SteeringController, text: str) -> None:
        """等待屏障对齐后提交一条 add 命令，制造并发写入。"""
        barrier.wait(2)
        controller.submit("t", SteeringCommand("add", text=text))

    threads = [
        threading.Thread(target=submit, args=(first, "甲")),
        threading.Thread(target=submit, args=(second, "乙")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)

    commands = first.consume("t")
    assert len(commands) == 2
    assert {command.text for command in commands} == {"甲", "乙"}


def test_add_rejects_write_roles() -> None:
    """add 只允许只读角色；写角色与不支持的 resume 动作都应被拒绝。"""
    with pytest.raises(ValueError, match="只读角色"):
        SteeringCommand("add", text="改文件", role="implement")
    with pytest.raises(ValueError, match="不支持"):
        SteeringCommand("resume")


def test_begin_run_keeps_only_the_current_run(tmp_path) -> None:
    """begin_run 清空上一轮遗留命令并返回它们，同时重置暂停标记。"""
    controller = SteeringController(tmp_path)
    controller.begin_run("t", "run-1")
    controller.submit("t", SteeringCommand("add", text="甲"))
    controller.submit(
        "t", SteeringCommand("add", text="旧", run_id="run-0")
    )
    controller.submit("t", SteeringCommand("replan"))
    controller.mark_paused("t")

    stale = controller.begin_run("t", "run-2")

    assert [item.action for item in stale] == ["add", "add", "replan"]
    assert controller.peek("t") == []
    assert controller.active_run_id("t") == "run-2"
    # 新 run 不继承上一轮的暂停标记。
    assert controller.is_paused("t") is False


def test_run_id_and_pause_survive_a_new_controller(tmp_path) -> None:
    """新 controller 从磁盘恢复 run_id、暂停标记与命令归属。"""
    first = SteeringController(tmp_path)
    first.begin_run("t", "run-1")
    first.submit("t", SteeringCommand("add", text="甲"))
    first.mark_paused("t")

    second = SteeringController(tmp_path)

    assert second.active_run_id("t") == "run-1"
    assert second.is_paused("t") is True
    assert [item.run_id for item in second.peek("t")] == ["run-1"]


def test_clear_returns_discarded_commands(tmp_path) -> None:
    """clear 返回被丢弃的命令并清空 run_id 与队列。"""
    controller = SteeringController(tmp_path)
    controller.begin_run("t", "run-1")
    controller.submit("t", SteeringCommand("cancel"))

    removed = controller.clear("t")

    assert [item.action for item in removed] == ["cancel"]
    assert controller.active_run_id("t") == ""
    assert controller.peek("t") == []


def test_pause_flag_is_cleared_by_controller_clear() -> None:
    """clear 同时清除暂停标记并清空队列。"""
    controller = SteeringController()
    controller.mark_paused("t")
    assert controller.is_paused("t") is True

    controller.clear("t")
    assert controller.is_paused("t") is False
    assert controller.peek("t") == []


# --------------------------------------------------------------------------
# 节点：add / cancel / replan
# --------------------------------------------------------------------------

def test_dispatch_node_appends_a_read_only_task() -> None:
    """dispatch 节点把 add 转成只读任务，分配 user-N id 并消费队列。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("add", text="检查错误处理", role="review"))
    node = make_steering_dispatch_node(controller, _settings())

    out = _invoke(node, _state(), None)

    assert out["tasks"][-1]["id"] == "user-1"
    assert out["tasks"][-1]["role"] == "review"
    assert out["task_status"]["user-1"] == "pending"
    assert out["steering_applied"][0]["action"] == "add"
    assert controller.peek("") == []


def test_dispatch_node_cancel_marks_pending_tasks_cancelled() -> None:
    """dispatch 节点遇 cancel 时把待办任务标为 cancelled 并置取消标志。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("cancel"))
    node = make_steering_dispatch_node(controller, _settings())

    out = _invoke(node, _state(), None)

    assert out["steering_cancelled"] is True
    assert out["task_status"]["t1"] == "cancelled"
    assert out["steering_applied"][0]["action"] == "cancel"


def test_dispatch_node_replan_sets_the_flag_and_counter() -> None:
    """replan 命令置重规划标志并把重规划计数加一。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("replan"))
    node = make_steering_dispatch_node(controller, _settings(max_replans=2))

    out = _invoke(node, _state(), None)

    assert out["steering_replan"] is True
    assert out["steering_replans"] == 1


def test_dispatch_node_replan_stops_at_the_limit() -> None:
    """重规划次数达上限时不再置标志，只记录上限说明。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("replan"))
    node = make_steering_dispatch_node(controller, _settings(max_replans=2))

    out = _invoke(node, _state(steering_replans=2), None)

    assert "steering_replan" not in out
    assert "上限" in out["steering_applied"][0]["detail"]


def test_step_node_add_appends_a_plan_step_in_direct_mode() -> None:
    """direct 模式下 step 节点把 add 追加为新的只读计划步骤。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("add", text="补一个只读检查"))
    node = make_steering_step_node(controller, _settings())

    out = _invoke(
        node,
        _state(
            execution_mode="direct", plan=["做 A"], plan_kinds=["explore"]
        ),
        None,
    )

    assert out["plan"] == ["做 A", "补一个只读检查"]
    assert out["plan_kinds"] == ["explore", "explore"]


def test_final_node_consumes_late_cancel_and_ignores_replan() -> None:
    """final 节点消费迟到的 cancel，并标记 replan 未执行。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("cancel"))
    controller.submit("", SteeringCommand("replan"))
    node = make_steering_final_node(controller, _settings())

    out = _invoke(node, _state(), None)

    assert out["steering_cancelled"] is True
    actions = [item["action"] for item in out["steering_applied"]]
    assert actions == ["cancel", "replan"]
    assert "未执行" in out["steering_applied"][1]["detail"]


def test_dispatch_node_applies_every_add_in_one_batch() -> None:
    """同批多条 /add 必须都落地：id 要基于累积后的列表分配。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("add", text="甲", role="explore"))
    controller.submit("", SteeringCommand("add", text="乙", role="review"))
    node = make_steering_dispatch_node(controller, _settings())

    out = _invoke(node, _state(), None)

    assert [task["id"] for task in out["tasks"]] == ["t1", "user-1", "user-2"]
    assert [task["goal"] for task in out["tasks"][1:]] == ["甲", "乙"]
    assert out["task_status"]["user-1"] == "pending"
    assert out["task_status"]["user-2"] == "pending"
    assert [item["task_id"] for item in out["steering_applied"]] == [
        "user-1",
        "user-2",
    ]


def test_step_node_applies_every_add_in_one_batch() -> None:
    """step 节点在一批内应用全部 add，角色映射到对应步骤类型。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("add", text="甲", role="explore"))
    controller.submit("", SteeringCommand("add", text="乙", role="test"))
    node = make_steering_step_node(controller, _settings())

    out = _invoke(
        node,
        _state(
            execution_mode="direct", plan=["做 A"], plan_kinds=["explore"]
        ),
        None,
    )

    assert out["plan"] == ["做 A", "甲", "乙"]
    assert out["plan_kinds"] == ["explore", "explore", "verify"]


def test_cancel_wins_over_add_in_the_same_batch() -> None:
    """cancel 是终态：同批随后的 add 不能再变成 pending 任务。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("cancel"))
    controller.submit("", SteeringCommand("add", text="取消后追加"))
    node = make_steering_plan_node(controller, _settings())

    out = _invoke(node, _state(), None)

    assert out["steering_cancelled"] is True
    assert "tasks" not in out
    assert out["task_status"] == {"t1": "cancelled"}
    assert [item["action"] for item in out["steering_applied"]] == [
        "cancel",
        "add",
    ]
    assert "未执行" in out["steering_applied"][1]["detail"]


def test_dispatch_node_counts_multiple_replans_once() -> None:
    """同批多条 replan 只计一次，第二条标注已包含。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("replan"))
    controller.submit("", SteeringCommand("replan"))
    node = make_steering_dispatch_node(controller, _settings(max_replans=2))

    out = _invoke(node, _state(), None)

    assert out["steering_replan"] is True
    assert out["steering_replans"] == 1
    assert "已包含" in out["steering_applied"][1]["detail"]


# --------------------------------------------------------------------------
# direct 模式步内取消：只消费 cancel，其它指令留给语义边界
# --------------------------------------------------------------------------

def test_steering_cancel_node_consumes_only_cancel_and_keeps_others() -> None:
    """步内取消节点只消费 cancel，把 add/replan 留给后续语义边界。"""
    controller = SteeringController()
    controller.submit("t", SteeringCommand("cancel"))
    controller.submit("t", SteeringCommand("add", text="稍后执行", role="review"))
    controller.submit("t", SteeringCommand("replan"))
    node = make_steering_cancel_node(controller, _settings())

    out = _invoke(
        node, _state(), {"configurable": {"thread_id": "t"}}
    )

    assert out["steering_cancelled"] is True
    assert out["steering_applied"][0]["action"] == "cancel"
    # add/replan 没有被步内节点吃掉，交给下一个边界
    assert [item.action for item in controller.peek("t")] == ["add", "replan"]


def test_steering_cancel_node_is_a_noop_without_cancel() -> None:
    """没有 cancel 时步内节点不做任何状态改动，队列保持原样。"""
    controller = SteeringController()
    controller.submit("t", SteeringCommand("add", text="稍后执行", role="review"))
    node = make_steering_cancel_node(controller, _settings())

    out = _invoke(
        node, _state(), {"configurable": {"thread_id": "t"}}
    )

    assert out == {}
    assert [item.action for item in controller.peek("t")] == ["add"]


def test_route_after_steering_cancel_follows_the_actual_message() -> None:
    """取消后按最后消息形态路由：工具调用去审批、文本去验证、结果回 act。"""
    assert route_after_steering_cancel(_state(steering_cancelled=True)) == (
        STEERING_FINAL
    )
    with_tool = _state(
        messages=[
            AIMessage(
                content="",
                tool_calls=[{"id": "c1", "name": "read_file", "args": {}}],
            )
        ]
    )
    assert route_after_steering_cancel(with_tool) == APPROVE
    without_tool = _state(messages=[AIMessage(content="做完了")])
    assert route_after_steering_cancel(without_tool) == VERIFY
    tool_result = _state(
        messages=[ToolMessage(content="ok", tool_call_id="c1")]
    )
    assert route_after_steering_cancel(tool_result) == ACT


def test_route_after_steering_plan_stops_scheduler_on_cancel() -> None:
    """计划阶段遇取消走汇总，否则进入写入门继续调度。"""
    assert route_after_steering_plan(_state(steering_cancelled=True)) == SYNTHESIZE
    assert route_after_steering_plan(_state()) == "write_gate"


def test_contract_gate_stops_scheduler_and_routes_to_clarification() -> None:
    """契约含未决项或计划评审失败时，停止调度并转澄清/汇总。"""
    blocked = _state(contract_unknowns=["币种未指定"])
    assert route_after_steering_plan(blocked) == SYNTHESIZE
    assert route_after_synthesize(blocked) == STEERING_FINAL

    review_failed = _state(plan_review_failed=True)
    assert route_after_steering_plan(review_failed) == SYNTHESIZE
    assert route_after_synthesize(review_failed) == STEERING_FINAL


# --------------------------------------------------------------------------
# pause：真实 interrupt/resume
# --------------------------------------------------------------------------

def _pause_graph(controller: SteeringController):
    """构建只含 steering 节点的最小图，用 MemorySaver 保留 interrupt 状态。"""
    graph = StateGraph(AgentState)
    graph.add_node("steering", make_steering_plan_node(controller, _settings()))
    graph.add_edge(START, "steering")
    graph.add_edge("steering", END)
    return graph.compile(checkpointer=MemorySaver())


def _collect(graph, payload, config) -> list[dict[str, Any]]:
    """以 updates 流模式驱动图执行并收集 update 字典。"""

    async def run() -> list[dict[str, Any]]:
        """异步收集 astream 产出的每个 update 块。"""
        # 单 stream_mode 时 astream 直接产出 update 字典，不再包 (mode, data)
        return [
            chunk
            async for chunk in graph.astream(
                payload, config, stream_mode="updates"
            )
        ]

    return _run(run())


def test_pause_interrupts_and_requeues_sibling_commands() -> None:
    """pause 触发 interrupt；同批 add 回填队列，resume 后才落地计划。"""
    controller = SteeringController()
    controller.submit("t", SteeringCommand("pause"))
    controller.submit("t", SteeringCommand("add", text="暂停后追加"))
    graph = _pause_graph(controller)
    config = {"configurable": {"thread_id": "t"}}

    chunks = _collect(graph, {"messages": []}, config)

    assert any("__interrupt__" in chunk for chunk in chunks)
    # pause 已消费；同批的 add 被回填，恢复后才应用
    assert [c.action for c in controller.peek("t")] == ["add"]
    assert controller.is_paused("t") is True

    resumed = _collect(graph, Command(resume={"steering": "resume"}), config)

    applied = [
        item
        for chunk in resumed
        for item in (chunk.get("steering") or {}).get("steering_applied") or []
    ]
    assert applied and applied[0]["action"] == "add"
    assert controller.is_paused("t") is False
    snapshot = graph.get_state(config)
    assert snapshot.values["plan"] == ["暂停后追加"]


# --------------------------------------------------------------------------
# 编排器：取消派发与跳过未合并 patch
# --------------------------------------------------------------------------

def test_dispatch_does_not_start_workers_after_cancel() -> None:
    """取消后编排派发不再启动任何 worker，任务直接标为 cancelled。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("cancel"))
    called: list[str] = []

    async def runner(task, **_kwargs):
        """worker 桩：记录被调用的任务 id 并返回成功结果。"""
        called.append(task["id"])
        return WorkerResult(task_id=task["id"], role=task["role"], status="success")

    node = make_dispatch_node(
        worker_runner=runner,
        settings=_settings(),
        steering=controller,
    )

    out = _run(node(_state(), None))

    assert called == []
    assert out["task_status"]["t1"] == "cancelled"


class _MergeSandbox:
    """合并沙箱桩：记录执行的 git 命令并返回成功结果。"""

    def __init__(self) -> None:
        """初始化命令记录列表。"""
        self.commands: list[str] = []

    def run(self, command: str, *, cwd: str | None = None, timeout: int | None = None):
        """记录命令并返回成功退出码，模拟合并执行。"""
        self.commands.append(command)
        return ExecResult(command=command, exit_code=0, stdout="", stderr="", duration_ms=1)


def test_dispatch_discards_patches_when_cancel_arrives_mid_batch() -> None:
    """worker 执行中途收到 cancel 时丢弃其 patch，不执行合并。"""
    controller = SteeringController()

    async def runner(task, **_kwargs):
        """worker 桩：提交 cancel 后返回带 patch 的成功结果。"""
        controller.submit("", SteeringCommand("cancel"))
        return WorkerResult(
            task_id=task["id"],
            role="implement",
            status="success",
            summary="做完了",
            patch_path="/ws/.agent/patches/t1.patch",
        )

    sandbox = _MergeSandbox()
    node = make_dispatch_node(
        worker_runner=runner,
        settings=_settings(orchestrator_task_retries=0),
        sandbox=sandbox,  # type: ignore[arg-type]
        root="/ws",
        steering=controller,
    )

    out = _run(
        node(
            _state(
                tasks=[
                    {
                        "id": "t1",
                        "role": "implement",
                        "goal": "改",
                        "write_scope": ["app/a.py"],
                        "depends_on": [],
                    }
                ],
                task_status={"t1": "pending"},
            ),
            None,
        )
    )

    record = out["worker_results"][0]
    assert record["status"] == "cancelled"
    assert record["merged"] is False
    assert sandbox.commands == []


# --------------------------------------------------------------------------
# 编排器：用户重规划保留已完成任务
# --------------------------------------------------------------------------

class _Structured:
    """结构化输出桩：返回固定结果并统计调用次数。"""

    def __init__(self, result: Any) -> None:
        """保存固定返回结果并初始化调用计数。"""
        self.result = result
        self.calls = 0

    def with_retry(self, **_kwargs: Any) -> _Structured:
        """返回自身，跳过真实的重试包装。"""
        return self

    async def ainvoke(self, messages: Any, config: Any = None) -> Any:
        """累加调用次数并返回预设结果。"""
        self.calls += 1
        return self.result


class _StructuredLLM:
    """LLM 桩：把 with_structured_output 委托给 _Structured。"""

    def __init__(self, structured: _Structured) -> None:
        """保存结构化输出桩。"""
        self.structured = structured

    def with_structured_output(self, schema: Any, **_kwargs: Any) -> _Structured:
        """忽略 schema，返回已保存的结构化输出桩。"""
        return self.structured


def test_replan_keeps_completed_tasks_and_prefixes_new_ids() -> None:
    """用户重规划保留已完成任务，新任务 id 加 rN- 前缀。"""
    graph = TaskGraph(
        tasks=[TaskSpec(id="t1", role="explore", goal="检查剩余边界")]
    )
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(graph)), _settings()
    )
    state = _state(
        workflow="parallel_readonly",
        repo_summary={"file_count": 50},
        tasks=[{"id": "done", "role": "explore", "goal": "已完成", "depends_on": []}],
        task_status={"done": "success"},
        worker_results=[
            {
                "task_id": "done",
                "role": "explore",
                "attempt": 1,
                "status": "success",
                "summary": "结论",
            }
        ],
        steering_replan=True,
        steering_replans=1,
    )

    out = _run(node(state, None))

    assert out["tasks"][0]["id"] == "done"
    assert out["task_status"]["done"] == "success"
    assert out["tasks"][1]["id"] == "r1-t1"
    assert out["task_status"]["r1-t1"] == "pending"
    assert out["steering_replan"] is False
    assert "保留 1 个已完成任务" in out["workflow_revised_reason"]


def test_replan_after_a_merged_patch_downgrades_new_write_tasks() -> None:
    """已合并 patch 后，重规划产出的写任务降级为只读。"""
    graph = TaskGraph(
        tasks=[
            TaskSpec(
                id="t1",
                role="implement",
                goal="再改一处",
                write_scope=["app/a.py"],
            )
        ]
    )
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(graph)),
        _settings(orchestrator_write_enabled=True),
        allow_write=True,
    )
    state = _state(
        workflow="orchestrated_implement",
        repo_summary={"file_count": 50},
        tasks=[{"id": "done", "role": "implement", "goal": "已合并"}],
        task_status={"done": "success"},
        worker_results=[
            {
                "task_id": "done",
                "role": "implement",
                "attempt": 1,
                "status": "success",
                "merged": True,
                "summary": "已合并",
            }
        ],
        steering_replan=True,
        steering_replans=1,
    )

    out = _run(node(state, None))

    new_tasks = [task for task in out["tasks"] if task["id"] != "done"]
    assert new_tasks
    assert all(task["role"] != "implement" for task in new_tasks)


def test_pending_commands_survive_a_controller_restart(tmp_path) -> None:
    """命令与暂停标记持久化：重启后可读可消费，消费后不再复活。"""
    first = SteeringController(tmp_path)
    first.submit("t", SteeringCommand("add", "检查边界", "review"))
    first.submit("t", SteeringCommand("replan", "换做法"))
    first.mark_paused("t")

    second = SteeringController(tmp_path)
    assert [item.action for item in second.peek("t")] == ["add", "replan"]
    assert second.is_paused("t")

    consumed = second.consume("t")
    assert [item.action for item in consumed] == ["add", "replan"]

    third = SteeringController(tmp_path)
    assert third.peek("t") == []
    assert third.is_paused("t")


def test_clear_removes_persisted_state(tmp_path) -> None:
    """clear 落到磁盘：重启后队列与暂停标记都为空。"""
    first = SteeringController(tmp_path)
    first.submit("t", SteeringCommand("cancel"))
    first.mark_paused("t")
    first.clear("t")

    second = SteeringController(tmp_path)
    assert second.peek("t") == []
    assert second.is_paused("t") is False


def test_corrupt_state_file_is_ignored(tmp_path) -> None:
    """状态文件损坏时忽略之，按空状态启动而不抛异常。"""
    first = SteeringController(tmp_path)
    first.submit("t", SteeringCommand("add", "x", "review"))
    for path in tmp_path.glob("*.json"):
        path.write_text("{not json", encoding="utf-8")

    second = SteeringController(tmp_path)
    assert second.peek("t") == []


def test_abort_stops_and_marks_aborted() -> None:
    """abort 命令同样停止调度，并额外置 aborted 标记。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("abort"))
    node = make_steering_dispatch_node(controller, _settings())

    out = _invoke(node, _state(), None)

    assert out["steering_cancelled"] is True
    assert out["steering_aborted"] is True
    assert out["steering_applied"][0]["action"] == "abort"


def test_rollback_stops_and_records_steps() -> None:
    """rollback 停止调度并把回退步数写入状态。"""
    controller = SteeringController()
    controller.submit("", SteeringCommand("rollback", text="2"))
    node = make_steering_dispatch_node(controller, _settings())

    out = _invoke(node, _state(), None)

    assert out["steering_cancelled"] is True
    assert out["steering_rollback_steps"] == 2
    assert out["steering_applied"][0]["action"] == "rollback"


def test_patch_updates_contract_and_plan_version() -> None:
    """patch 合并契约字段、递增 plan_version 并触发重规划。"""
    controller = SteeringController()
    controller.submit(
        "",
        SteeringCommand(
            "patch",
            text='{"goal": "新的目标", "constraints": ["只改 a.py"]}',
        ),
    )
    node = make_steering_dispatch_node(controller, _settings())

    out = _invoke(
        node,
        _state(
            contract={"goal": "旧目标", "acceptance": []},
            plan_version=3,
        ),
        None,
    )

    assert out["contract"]["goal"] == "新的目标"
    assert out["contract"]["constraints"] == ["只改 a.py"]
    assert out["plan_version"] == 4
    assert out["steering_replan"] is True
    assert out["steering_applied"][0]["action"] == "patch"


def test_patch_rejects_unknown_fields() -> None:
    """patch 只接受白名单字段，rollback 步数必须为数字。"""
    with pytest.raises(ValueError):
        SteeringCommand("patch", text='{"tasks": []}')
    with pytest.raises(ValueError):
        SteeringCommand("rollback", text="not-a-number")


def test_route_after_steering_plan_replans_on_patch() -> None:
    """重规划标志让计划路由跳回 plan_tasks。"""
    assert (
        route_after_steering_plan(_state(steering_replan=True))
        == "plan_tasks"
    )
