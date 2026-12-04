"""事件驱动 DAG 调度器：依赖即时解锁、失败短路、动态扩展与重试。"""

from __future__ import annotations

import asyncio
import itertools
import threading
import time
from typing import Any

import pytest

from ubismart.config import Settings
from ubismart.knowledge.store import current_knowledge_run_id
from ubismart.llm.ratelimit import GLOBAL_LIMITER
from ubismart.orchestrator import scheduler_run as scheduler_runtime
from ubismart.orchestrator.contracts import WorkerResult
from ubismart.orchestrator.scheduler import make_scheduler_node
from ubismart.orchestrator.scheduler_run import SchedulerRun
from ubismart.session.steering import SteeringCommand, SteeringController
from ubismart.session.worker_journal import (
    WorkerJournal,
    request_fingerprint,
    task_fingerprint,
    workspace_fingerprint,
)


@pytest.fixture(autouse=True)
def _reset_global_limiter():
    """scheduler 的 429 会写进程级冷却；不让跨用例污染。"""
    GLOBAL_LIMITER.configure(None)
    GLOBAL_LIMITER.reset()
    yield
    GLOBAL_LIMITER.reset()


def _settings(**overrides: Any) -> Settings:
    """构造调度器默认配置，可覆盖并发/重试等个别字段。"""
    base = {
        "orchestrator_max_concurrent_workers": 2,
        "orchestrator_task_retries": 0,
        "orchestrator_checkpoint_every": 20,
        "orchestrator_run_deadline_s": 0,
        "orchestrator_max_tasks": 6,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


def _task(
    task_id: str,
    *,
    deps: list[str] | None = None,
    role: str = "explore",
    write_scope: list[str] | None = None,
) -> dict[str, Any]:
    """生成最小任务字典，可指定依赖、角色与写范围。"""
    return {
        "id": task_id,
        "role": role,
        "goal": task_id,
        "inputs": [],
        "acceptance": [],
        "depends_on": deps or [],
        "depends_mode": "full",
        "write_scope": write_scope or [],
    }


def _state(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """构造全 pending 的调度状态，供节点用例驱动。"""
    return {
        "request": "做事",
        "cwd": "/ws",
        "tasks": tasks,
        "task_status": {str(task["id"]): "pending" for task in tasks},
        "task_attempts": {},
        "worker_results": [],
        "orchestrator_round": 0,
        "task_extensions_seen": 0,
    }


def _result(
    task: dict[str, Any],
    *,
    status: str = "success",
    patch_path: str = "",
) -> WorkerResult:
    """由任务字典生成成功/失败的 WorkerResult 桩。"""
    return WorkerResult(
        task_id=str(task["id"]),
        role=str(task["role"]),
        worker_id=f"{task['role']}:{task['id']}",
        goal=str(task["goal"]),
        status=status,  # type: ignore[arg-type]
        summary=status,
        patch_path=patch_path,
    )


def test_dependent_starts_as_soon_as_its_predecessor_finishes() -> None:
    """依赖一解锁就启动，而不是等整批跑完：事件驱动调度的核心收益。"""
    # 记录**执行顺序**而不是时间戳：满载 runner 上单调时钟粒度可能到
    # 15.6ms，先后事件会取到同一个值，严格 `<` 会误判为回归。
    timeline: list[tuple[str, str]] = []
    b_started = asyncio.Event()

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """假 worker：记录起止顺序，并让 c 等待 b 启动以暴露串行实现。"""
        task_id = str(task["id"])
        timeline.append(("start", task_id))
        if task_id == "a":
            await asyncio.sleep(0.05)
        elif task_id == "c":
            # 让 c 必须等 b 先启动：旧实现（等 c 结束才启动 b）会在这里
            # 超时，从而由下面的顺序断言稳定地暴露出来。
            try:
                await asyncio.wait_for(b_started.wait(), timeout=15.0)
            except TimeoutError:
                pass
        elif task_id == "b":
            b_started.set()
        timeline.append(("end", task_id))
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b", deps=["a"]), _task("c")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    starts = {
        task_id: index
        for index, (kind, task_id) in enumerate(timeline)
        if kind == "start"
    }
    ends = {
        task_id: index
        for index, (kind, task_id) in enumerate(timeline)
        if kind == "end"
    }
    # 旧实现会等 c 结束才启动 b；事件驱动下 b 应在 a 结束后立即启动。
    assert starts["b"] < ends["c"]
    assert out["task_status"] == {"a": "success", "b": "success", "c": "success"}


def test_worker_hard_token_slice_is_not_the_admission_reserve() -> None:
    """准入预留只有 2k，但 worker 硬上限必须容纳固定系统提示。"""
    seen: list[tuple[str, int | None]] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录任务 id 与 max_tokens，用于断言硬上限。"""
        seen.append((str(task["id"]), task.get("max_tokens")))
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_total_tokens=500_000),
        steering=SteeringController(),
    )
    asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    # explore 的准入预留是 2000；执行硬上限应取独立下限 32k。
    assert seen == [("a", 32_000)]


def test_disabled_total_budget_keeps_workers_uncapped() -> None:
    """`orchestrator_total_tokens=0` 是显式的“不限制”，不要偷偷加下限。"""
    seen: list[int | None] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录 max_tokens，用于断言不限制时为 None。"""
        seen.append(task.get("max_tokens"))
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_total_tokens=0),
        steering=SteeringController(),
    )
    asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert seen == [None]


def test_configured_task_token_budget_is_used_as_the_hard_cap() -> None:
    """显式配置的单任务 token 预算优先于角色下限，作为 worker 硬上限。"""
    seen: list[int | None] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录 max_tokens，用于断言显式预算优先。"""
        seen.append(task.get("max_tokens"))
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_total_tokens=500_000,
            orchestrator_task_tokens=12_000,
        ),
        steering=SteeringController(),
    )
    asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert seen == [12_000]


def test_write_roles_get_a_larger_hard_token_floor() -> None:
    """写角色（implement）硬上限高于只读角色，容得下更大代码上下文。"""
    seen: dict[str, int | None] = {}

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """按任务记录 max_tokens，用于比较写/只读角色下限。"""
        seen[str(task["id"])] = task.get("max_tokens")
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_total_tokens=500_000),
        steering=SteeringController(),
    )
    asyncio.run(
        node(
            _state(
                [
                    _task("i", role="implement", write_scope=["a.py"]),
                    _task("r", role="review"),
                ]
            ),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert seen["i"] == 64_000
    assert seen["r"] == 32_000


def test_document_worker_gets_role_budget_not_admission_reserve() -> None:
    """document 角色硬上限取角色总预算，而不是很小的准入预留值。"""
    seen: list[tuple[str, int | None]] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录任务 id 与 max_tokens，用于断言 document 角色预算。"""
        seen.append((str(task["id"]), task.get("max_tokens")))
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_total_tokens=500_000),
        steering=SteeringController(),
    )
    asyncio.run(
        node(
            _state([_task("d", role="document")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    # document 的准入预留只有 6k，但硬上限应取角色总预算 120k。
    assert seen == [("d", 120_000)]


def test_failure_blocks_dependents_without_waiting_for_the_whole_batch() -> None:
    """某任务失败立即把下游置 blocked，同时不影响同批其他独立任务。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """a 立即失败、其余稍后成功，验证下游被阻塞。"""
        if task["id"] == "a":
            return _result(task, status="failed")
        await asyncio.sleep(0.05)
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_task_retries=0),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b", deps=["a"]), _task("c")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["task_status"]["a"] == "failed"
    assert out["task_status"]["b"] == "blocked"
    assert out["task_status"]["c"] == "success"


def test_dynamic_readonly_proposal_is_scheduled() -> None:
    """worker 提议的只读任务会被动态扩展进任务图并调度，带 ext- 前缀。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """a 完成时提议一个只读任务，验证动态扩展。"""
        result = _result(task)
        if task["id"] == "a":
            result.proposed_tasks = [
                {"role": "review", "goal": "补一轮审查", "inputs": []}
            ]
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert [r["task_id"] for r in out["worker_results"]] == ["a", "ext-1"]
    assert out["task_extensions_applied"][0]["id"] == "ext-1"


def test_retry_carries_the_previous_failure_context() -> None:
    """重试时给任务打 escalate 并附上次失败摘要，避免原样重跑同一错误。"""
    seen: list[dict[str, Any]] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """首次失败并带摘要、第二次成功，用于断言重试上下文。"""
        seen.append(dict(task))
        if len(seen) == 1:
            result = _result(task, status="failed")
            result.summary = "第一次失败"
            return result
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_task_retries=1),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert len(seen) == 2
    assert seen[0]["escalate"] is False
    assert seen[1]["escalate"] is True
    assert seen[1]["retry_context"]["summary"] == "第一次失败"
    assert out["task_attempts"]["a"] == 2
    assert out["task_status"]["a"] == "success"


def test_worker_runs_with_the_knowledge_context() -> None:
    """worker 执行期间知识库 run_id 上下文必须生效，供知识产物写入归属。"""
    seen: list[str] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录执行期知识库 run_id，验证上下文生效。"""
        seen.append(current_knowledge_run_id())
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(),
        steering=SteeringController(),
    )
    asyncio.run(
        node(
            {
                **_state([_task("a")]),
                "knowledge_run_id": "run-1",
            },
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert seen == ["run-1"]


def test_worker_outer_timeout_bounds_a_hanging_runner() -> None:
    """外层硬超时能兜住卡死的 worker：任务判失败并标记 timed_out。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """永久挂起的 worker，用于触发外层硬超时。"""
        await asyncio.sleep(30)
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_worker_hard_timeout_s=0.05),
        steering=SteeringController(),
    )
    started = time.monotonic()
    out = asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert time.monotonic() - started < 5
    assert out["task_status"]["a"] == "failed"
    assert out["worker_results"][0]["timed_out"] is True
    assert "外层超时" in out["worker_results"][0]["summary"]


def test_completed_implement_is_not_relaunched_while_waiting_for_merge(
    monkeypatch,
) -> None:
    """一个 implement 完成、另一个还在跑时，前者只能等合并，不能被重排。"""
    async def fake_merge(sandbox, root, records, *, allow_overlap=False):  # noqa: ANN001
        """假原子合并：所有记录都返回成功。"""
        return {
            record["task_id"]: (True, "", ["snap"]) for record in records
        }

    monkeypatch.setattr(
        "ubismart.orchestrator.merge_queue.merge_implement_patches_atomic",
        fake_merge,
    )
    calls: dict[str, int] = {}

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """a 先完成、b 较慢，验证 a 完成后不重复启动。"""
        task_id = str(task["id"])
        calls[task_id] = calls.get(task_id, 0) + 1
        await asyncio.sleep(0.01 if task_id == "a" else 0.08)
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_max_concurrent_workers=2),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state(
                [
                    _task("a", role="implement"),
                    _task("b", role="implement"),
                ]
            ),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert calls == {"a": 1, "b": 1}
    assert out["task_status"] == {"a": "success", "b": "success"}
    # 合并进了主工作区：必须把「待验证」交给父图，而不是只置 dirty。
    assert out["dirty"] is True
    assert out["run_dirty"] is True
    assert out["pending_verification"] is True


def test_merge_backpressure_limits_concurrent_implement(monkeypatch) -> None:
    """待合并队列有上限时，超出背压的 implement 不同时启动，最多跑一个。"""
    async def fake_merge(sandbox, root, records, *, allow_overlap=False):  # noqa: ANN001
        """假原子合并：所有记录都返回成功。"""
        return {
            record["task_id"]: (True, "", ["snap"]) for record in records
        }

    monkeypatch.setattr(
        "ubismart.orchestrator.merge_queue.merge_implement_patches_atomic",
        fake_merge,
    )
    active = 0
    max_active = 0

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """统计 implement 的并发峰值，验证背压只放行一个。"""
        nonlocal active, max_active
        if task["role"] == "implement":
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.01)
            active -= 1
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_max_concurrent_workers=4,
            orchestrator_max_pending_merges=1,
        ),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state(
                [
                    _task("i1", role="implement"),
                    _task("i2", role="implement"),
                ]
            ),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert max_active == 1
    assert out["task_status"] == {"i1": "success", "i2": "success"}


def test_later_stage_readonly_task_is_not_blocked_by_the_write_barrier() -> None:
    """stage barrier 只约束 implement；后置只读任务可按依赖提前启动。"""
    started = asyncio.Event()
    release = asyncio.Event()

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """w1 阻塞等待释放、e2 置位启动事件，验证只读不受 barrier 拦截。"""
        if str(task["id"]) == "w1":
            await release.wait()
        else:
            started.set()
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_max_concurrent_workers=2),
        steering=SteeringController(),
    )
    state = _state(
        [
            _task("w1", role="implement", write_scope=["app"]),
            {**_task("e2"), "stage": 1},
        ]
    )

    async def run() -> dict[str, Any]:
        """异步场景：启动节点、等 e2 启动后释放 w1 并返回结果。"""
        task = asyncio.create_task(
            node(state, {"configurable": {"thread_id": "t"}})
        )
        # 若 e2 仍被 stage barrier 挡住，这里会超时。
        await asyncio.wait_for(started.wait(), timeout=2.0)
        release.set()
        return await task

    out = asyncio.run(run())

    assert out["task_status"]["e2"] == "success"
    assert out["task_status"]["w1"] == "success"


def test_checkpoint_boundary_does_not_cap_launches() -> None:
    """边界只控制“何时返回”，不再限制“这一边界能启动几个”。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """立即成功的 worker，验证边界不限制启动数。"""
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_max_concurrent_workers=4,
            orchestrator_checkpoint_every=2,
        ),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b"), _task("c"), _task("d")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    # 旧实现每边界最多启动 checkpoint_every 个，只会跑 2 个。
    assert len(out["worker_results"]) == 4
    assert out["scheduler_done"] is True


def test_checkpoint_boundary_keeps_dispatching_without_steering() -> None:
    """边界不再 drain 在飞任务；没有用户指令就继续补位。"""

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """立即成功的 worker，验证无指令时继续补位。"""
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_checkpoint_every=2),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b"), _task("c")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["scheduler_done"] is True
    assert len(out["worker_results"]) == 3


def test_pause_stops_new_dispatch_at_the_next_boundary() -> None:
    """pause 仍保留 drain 语义：在飞任务跑完，未派发的留在 pending。"""
    steering = SteeringController()

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """a 完成时提交 pause，验证在飞跑完、b 留 pending。"""
        if str(task["id"]) == "a":
            steering.submit("t", SteeringCommand(action="pause"))
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_max_concurrent_workers=1,
            orchestrator_checkpoint_every=1,
        ),
        steering=steering,
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["scheduler_continue"] is True
    assert [record["task_id"] for record in out["worker_results"]] == ["a"]
    assert out["task_status"]["b"] == "pending"
    # 指令必须留给 steering_dispatch 消费，scheduler 不能吞掉。
    assert [command.action for command in steering.peek("t")] == ["pause"]


async def _dummy_runner(
    task: dict[str, Any], **_kwargs: Any
) -> WorkerResult:
    """默认 worker runner：直接返回成功结果，供 SchedulerRun 用例。"""
    return _result(task)


def _scheduler_run(state: dict[str, Any], settings: Settings) -> SchedulerRun:
    """用占位 runner 构造 SchedulerRun，供进度检查点用例。"""
    return SchedulerRun(
        state,
        {"configurable": {"thread_id": "t"}},
        worker_runner=_dummy_runner,
        settings=settings,
        steering=SteeringController(),
    )


def test_progress_checkpoint_restores_completed_tasks(tmp_path) -> None:
    """软检查点恢复已完成任务，但丢弃工具轨迹（那只是上次运行的计量）。"""
    state = {
        **_state([_task("a"), _task("b")]),
        "plan_version": 3,
        "recovery_notice": "上次运行中断",
    }
    settings = _settings(audit_dir=str(tmp_path))
    first = _scheduler_run(state, settings)
    first.results.append(
        {
            "task_id": "a",
            "role": "explore",
            "status": "success",
            "summary": "done",
            "attempt": 1,
            "tool_calls": [{"name": "file_read"}],
        }
    )
    first.status["a"] = "success"
    first.attempts["a"] = 1
    asyncio.run(first._save_progress())

    second = _scheduler_run(state, settings)
    asyncio.run(second._restore_progress())

    assert second.status["a"] == "success"
    assert [record["task_id"] for record in second.results] == ["a"]
    assert second.results[0]["reused"] is True
    # 工具轨迹是上一次运行的计量，不进入软检查点。
    assert second.results[0]["tool_calls"] == []
    assert [record["task_id"] for record in second.reused_records] == ["a"]


def test_progress_checkpoint_ignores_a_different_plan_version(tmp_path) -> None:
    """计划版本变化后旧检查点作废，不能把旧计划的完成状态套到新计划上。"""
    state = {**_state([_task("a")]), "plan_version": 3}
    settings = _settings(audit_dir=str(tmp_path))
    first = _scheduler_run(state, settings)
    first.results.append(
        {
            "task_id": "a",
            "role": "explore",
            "status": "success",
            "summary": "done",
            "attempt": 1,
        }
    )
    first.status["a"] = "success"
    asyncio.run(first._save_progress())

    newer = {
        **_state([_task("a")]),
        "plan_version": 4,
        "recovery_notice": "上次运行中断",
    }
    second = _scheduler_run(newer, settings)
    asyncio.run(second._restore_progress())

    assert second.results == []


def test_progress_checkpoint_skips_unmerged_implement(tmp_path) -> None:
    """未合并的 implement 不能被当作已完成复用，否则会丢掉尚未落地的改动。"""
    state = {
        **_state(
            [
                _task("w", role="implement", write_scope=["app"]),
                _task("x", role="implement", write_scope=["app2"]),
            ]
        ),
        "plan_version": 1,
        "recovery_notice": "上次运行中断",
    }
    settings = _settings(audit_dir=str(tmp_path))
    first = _scheduler_run(state, settings)
    first.results.extend(
        [
            {
                "task_id": "w",
                "role": "implement",
                "status": "success",
                "merged": True,
                "patch_path": "p1",
                "attempt": 1,
            },
            {
                "task_id": "x",
                "role": "implement",
                "status": "success",
                "merged": False,
                "patch_path": "p2",
                "attempt": 1,
            },
        ]
    )
    first.status.update({"w": "success", "x": "success"})
    asyncio.run(first._save_progress())

    second = _scheduler_run(state, settings)
    asyncio.run(second._restore_progress())

    assert [record["task_id"] for record in second.results] == ["w"]
    assert second.status["w"] == "success"
    assert second.status["x"] == "pending"


def test_high_risk_implement_escalates_on_first_attempt(
    tmp_path,
) -> None:
    """高风险写任务（多文件 write_scope、非 stage0）首次就升级到更强模型。"""
    seen: dict[str, bool] = {}

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录 escalate 标志，验证高风险写任务首次升级。"""
        seen[str(task["id"])] = bool(task.get("escalate"))
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(audit_dir=str(tmp_path)),
        steering=SteeringController(),
    )
    state = _state(
        [
            {
                **_task(
                    "w",
                    role="implement",
                    write_scope=["app/a.py", "pkg/b.py"],
                ),
                "stage": 1,
            }
        ]
    )

    asyncio.run(node(state, {"configurable": {"thread_id": "t"}}))

    assert seen["w"] is True


def test_simple_explore_stays_cheap_on_first_attempt(tmp_path) -> None:
    """简单只读任务首次不升级，避免无谓拉高成本。"""
    seen: dict[str, bool] = {}

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录 escalate 标志，验证简单只读首次不升级。"""
        seen[str(task["id"])] = bool(task.get("escalate"))
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(audit_dir=str(tmp_path)),
        steering=SteeringController(),
    )

    asyncio.run(
        node(
            _state([_task("e")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert seen["e"] is False


def test_refresh_worktree_base_uses_incremental_seed(
    monkeypatch, tmp_path
) -> None:
    """刷新 worktree 基线时走增量种子：以上一基线为 base_ref，只带本次路径。"""
    calls: list[dict[str, Any]] = []

    def fake_seed(sandbox, root, excludes, settings, **kwargs):  # noqa: ANN001
        """记录种子参数并返回新基线与路径，验证增量种子。"""
        calls.append(dict(kwargs))
        return "", "", "new-base", [], 0

    monkeypatch.setattr(
        "ubismart.orchestrator.implement._create_seed_commit",
        fake_seed,
    )
    state = _state(
        [_task("w", role="implement", write_scope=["app"])]
    )
    run = SchedulerRun(
        state,
        {"configurable": {"thread_id": "t"}},
        worker_runner=_dummy_runner,
        settings=_settings(audit_dir=str(tmp_path)),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
    )
    run.worktree_base = "old-base"

    assert asyncio.run(run._refresh_worktree_base({"app/a.py"})) is True

    assert run.worktree_base == "new-base"
    assert calls[0]["base_ref"] == "old-base"
    assert calls[0]["paths"] == ["app/a.py"]


def test_total_token_budget_blocks_tasks_that_really_do_not_fit() -> None:
    """总 token 预算放不下的任务被 blocked（不是失败），并记录耗尽状态与用量。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """每个任务消耗 2000 token，验证预算耗尽后阻塞。"""
        result = _result(task)
        result.input_tokens = 2_000
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_total_tokens=2_200,
            orchestrator_max_concurrent_workers=1,
        ),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    # 第一个 explore 预留 2000 并跑完（实际 2000）；第二个的 EWMA 估算
    # 已经是 2400，放不进剩余预算。
    assert out["task_status"]["a"] == "success"
    assert out["task_status"]["b"] == "blocked"
    assert out["token_budget_exhausted"] is True
    assert out["token_budget_limit"] == 2_200
    assert out["token_budget_spent"] == 2_000
    assert out["token_budget_reserved"] == 0


def test_observed_usage_lets_a_small_task_fit_where_static_reserve_would_not() -> None:
    """用实际观测用量估算后续需求，让小任务挤进静态预留会误判放不下的预算。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """每个任务仅耗 100 token，验证按实际用量估算。"""
        result = _result(task)
        result.input_tokens = 100
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_total_tokens=2_100,
            orchestrator_max_concurrent_workers=1,
        ),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    # 静态 2000 的预留会把第二个卡死；用实际用量（100 → 估算 500）后两者都能跑。
    assert out["task_status"] == {"a": "success", "b": "success"}
    assert out["token_budget_exhausted"] is False
    assert out["token_budget_spent"] == 200


def test_token_budget_defaults_to_500k() -> None:
    """未显式配置时总 token 预算默认 500k，两个小任务都能放行。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """立即成功的 worker，验证默认预算下两任务放行。"""
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["task_status"] == {"a": "success", "b": "success"}
    assert out["token_budget_exhausted"] is False
    assert out["token_budget_limit"] == 500_000


def test_budget_exhaustion_cancels_readonly_inflight_but_keeps_implement() -> None:
    """预算耗尽：停派发、取消只读在飞；implement 的成果仍然保留。"""

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """a 快速耗预算，b/c 挂起，验证只读被取消、写保留。"""
        if task["id"] == "a":
            await asyncio.sleep(0.02)
            result = _result(task)
            result.input_tokens = 2_000
            return result
        await asyncio.sleep(10)
        return _result(task)

    tasks = []
    for task_id, role in (("a", "implement"), ("b", "explore"), ("c", "explore")):
        task = _task(task_id, role=role)
        task["max_tokens"] = 1_000
        tasks.append(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_total_tokens=2_500,
            orchestrator_max_concurrent_workers=2,
        ),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state(tasks),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["token_budget_exhausted"] is True
    assert out["task_status"]["a"] == "success"
    assert out["task_status"]["b"] == "cancelled"
    assert out["task_status"]["c"] == "blocked"


def test_rate_limit_backoff_requeues_the_task() -> None:
    """遇到 429 触发退避后重新入队；重试一次即可成功，且算在重试额度内。"""
    attempts: dict[str, int] = {}

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """首次返回 429、重试成功，验证退避重入队。"""
        task_id = str(task["id"])
        attempts[task_id] = attempts.get(task_id, 0) + 1
        if attempts[task_id] == 1:
            result = _result(task, status="failed")
            result.summary = "429 Too Many Requests"
            return result
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_task_retries=1,
            orchestrator_rate_limit_backoff_s=0.01,
        ),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert attempts["a"] == 2
    assert out["task_status"]["a"] == "success"


def test_rate_limit_state_is_exposed_for_the_next_boundary() -> None:
    """429 之后 scheduler 返回的 state 必须带着降并发结果。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """始终返回 429，验证 scheduler 暴露降并发状态。"""
        result = _result(task, status="failed")
        result.summary = "429 Too Many Requests"
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_max_concurrent_workers=4,
            orchestrator_task_retries=0,
            orchestrator_rate_limit_backoff_s=0.01,
        ),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    saved = out["scheduler_rate_limit"]
    assert saved["current_limit"] < 4
    assert saved["streak"] >= 1
    assert saved["not_before_wall"] > 0


def test_deadline_does_not_finish_a_worker_that_never_started(
    monkeypatch,
) -> None:
    """排队等 semaphore 的任务不能只发 finished、不发 started。"""
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        scheduler_runtime, "get_stream_writer", lambda: events.append
    )

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        # 第一个 worker 持住唯一的并发槽，直到 deadline 把它 cancel。
        """持住唯一并发槽，验证 deadline 时未启动任务不发 finished。"""
        await asyncio.sleep(5)
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_max_concurrent_workers=1,
            orchestrator_run_deadline_s=1,
        ),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    started = {
        str(event.get("task_id"))
        for event in events
        if event.get("type") == "worker_started"
    }
    finished = {
        str(event.get("result", {}).get("task_id"))
        for event in events
        if event.get("type") == "worker_finished"
    }
    # 关键不变量：finished 必须是 started 的子集，不能出现“只结束没开始”。
    assert finished <= started
    assert started == {"a"}
    assert out["task_status"]["b"] in {"blocked", "failed"}


def test_blocked_dependent_emits_task_blocked(monkeypatch) -> None:
    """下游因依赖失败被阻塞时要发 task_blocked 事件，并在原因里点明依赖。"""
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        scheduler_runtime, "get_stream_writer", lambda: events.append
    )

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """a 立即失败，验证下游发 task_blocked。"""
        if task["id"] == "a":
            return _result(task, status="failed")
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_task_retries=0),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b", deps=["a"])]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["task_status"]["b"] == "blocked"
    blocked = [
        event for event in events if event.get("type") == "task_blocked"
    ]
    assert blocked
    assert blocked[0]["task_id"] == "b"
    assert "依赖" in blocked[0]["reason"]


def test_deterministic_failure_is_not_retried() -> None:
    """确定性失败（如缺少 write_scope）重跑同样会失败，不浪费重试额度。"""
    seen: list[str] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """返回确定性失败摘要，验证不消耗重试。"""
        seen.append(str(task["id"]))
        result = _result(task, status="failed")
        result.summary = "implement 任务没有 write_scope，拒绝执行"
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_task_retries=1),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert seen == ["a"]
    assert out["task_attempts"]["a"] == 1
    assert out["task_status"]["a"] == "failed"


def test_semantic_failure_is_not_retried() -> None:
    """上下文超长属于语义失败，重跑同一输入只会再烧一次预算。"""
    seen: list[str] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """返回上下文超长失败，验证不重试。"""
        seen.append(str(task["id"]))
        result = _result(task, status="failed")
        result.summary = "maximum context length exceeded"
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_task_retries=1),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert seen == ["a"]
    assert out["task_attempts"]["a"] == 1
    assert out["task_status"]["a"] == "failed"


def test_transient_failure_is_still_retried() -> None:
    """临时性失败（503）应当重试，第二次成功即可完成任务。"""
    seen: list[str] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """首次返回 503、二次成功，验证临时失败会重试。"""
        seen.append(str(task["id"]))
        if len(seen) == 1:
            result = _result(task, status="failed")
            result.summary = "503 service unavailable"
            return result
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_task_retries=1,
            orchestrator_rate_limit_backoff_s=0.01,
        ),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert seen == ["a", "a"]
    assert out["task_status"]["a"] == "success"


def test_role_token_budget_blocks_remaining_tasks() -> None:
    """某角色预算用尽后，该角色其余任务被阻塞，并在 blocked_reason 标出角色。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """每个任务耗 100 token，验证角色预算耗尽后阻塞。"""
        result = _result(task)
        result.input_tokens = 100
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_vision_token_budget=100,
            orchestrator_max_concurrent_workers=1,
        ),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state(
                [
                    _task("a", role="vision"),
                    _task("b", role="vision"),
                ]
            ),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["task_status"]["a"] == "success"
    assert out["task_status"]["b"] == "blocked"
    assert "vision" in out["tasks"][1]["blocked_reason"]


def test_role_budgets_have_bounded_defaults() -> None:
    """各文档相关角色的默认 token 预算都有明确上限，避免单角色吃光全局预算。"""
    settings = _settings()

    assert settings.orchestrator_document_token_budget == 120_000
    assert settings.orchestrator_vision_token_budget == 60_000
    assert settings.orchestrator_author_token_budget == 60_000


def _clean_summary(head: str = "abc123") -> dict[str, Any]:
    """构造干净工作区的 repo_summary，供缓存复用指纹。"""
    return {
        "git": True,
        "git_root": True,
        "git_clean": True,
        "git_head": head,
        "file_count": 50,
        "test_file_count": 4,
    }


def _seed_journal(
    tmp_path: Any,
    task: dict[str, Any],
    *,
    status: str = "success",
    head: str = "abc123",
) -> WorkerJournal:
    """写入一条成功 worker journal，模拟可复用的缓存结论。"""
    journal = WorkerJournal(tmp_path / "worker_journal.jsonl")
    journal.record(
        thread_id="t",
        request_hash=request_fingerprint("做事"),
        task_hash=task_fingerprint(task),
        workspace_hash=workspace_fingerprint(_clean_summary(head)),
        role=str(task["role"]),
        status=status,
        attempt=1,
        result={
            **_result(task).model_dump(),
            "summary": "缓存结论",
            "findings": ["缓存发现"],
            "input_tokens": 999,
            "output_tokens": 111,
        },
    )
    return journal


def test_completed_readonly_result_is_reused_on_resume(tmp_path) -> None:
    """工作区未变时，已完成的只读任务结果被复用：不再调用 worker、token 记 0。"""
    task = _task("a")
    _seed_journal(tmp_path, task)
    calls: list[str] = []

    async def runner(task_data: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录实际调用，验证复用缓存时不调用 runner。"""
        calls.append(str(task_data["id"]))
        return _result(task_data)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(audit_dir=str(tmp_path)),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            {
                **_state([task]),
                "repo_summary": _clean_summary(),
            },
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert calls == []
    assert out["task_status"]["a"] == "success"
    record = out["worker_results"][0]
    assert record["reused"] is True
    assert record["summary"] == "缓存结论"
    assert record["input_tokens"] == 0
    assert record["output_tokens"] == 0


def test_reused_result_unblocks_dependents(tmp_path) -> None:
    """复用上游结果后，下游依赖同样立即解锁并正常执行。"""
    first = _task("a")
    second = _task("b", deps=["a"])
    _seed_journal(tmp_path, first)
    calls: list[str] = []

    async def runner(task_data: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录调用，验证复用上游后下游照常执行。"""
        calls.append(str(task_data["id"]))
        return _result(task_data)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(audit_dir=str(tmp_path)),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            {
                **_state([first, second]),
                "repo_summary": _clean_summary(),
            },
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert calls == ["b"]
    assert out["task_status"] == {"a": "success", "b": "success"}


def test_result_is_not_reused_when_workspace_changed(tmp_path) -> None:
    """工作区指纹（如 git head）变化后旧结果失效，必须重新执行。"""
    task = _task("a")
    _seed_journal(tmp_path, task, head="old-head")
    calls: list[str] = []

    async def runner(task_data: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录调用，验证工作区变化后不再复用。"""
        calls.append(str(task_data["id"]))
        return _result(task_data)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(audit_dir=str(tmp_path)),
        steering=SteeringController(),
    )
    asyncio.run(
        node(
            {
                **_state([task]),
                "repo_summary": _clean_summary(head="new-head"),
            },
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert calls == ["a"]


def test_partial_result_is_not_reused_by_default(tmp_path) -> None:
    """默认只复用 success；partial 结果不够可靠，不能被当成已完成。"""
    task = _task("a")
    _seed_journal(tmp_path, task, status="partial")
    calls: list[str] = []

    async def runner(task_data: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录调用，验证 partial 结果默认不复用。"""
        calls.append(str(task_data["id"]))
        return _result(task_data)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(audit_dir=str(tmp_path)),
        steering=SteeringController(),
    )
    asyncio.run(
        node(
            {
                **_state([task]),
                "repo_summary": _clean_summary(),
            },
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert calls == ["a"]


def test_implement_results_are_never_journaled(tmp_path) -> None:
    """写任务结果不进 worker journal：其副作用已落到工作区，复用语义不成立。"""
    task = _task("i1", role="implement")

    async def runner(task_data: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """执行 implement，验证其结果不写入 journal。"""
        return _result(task_data)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(audit_dir=str(tmp_path)),
        steering=SteeringController(),
    )
    asyncio.run(
        node(
            {
                **_state([task]),
                "repo_summary": _clean_summary(),
            },
            {"configurable": {"thread_id": "t"}},
        )
    )

    journal = WorkerJournal(tmp_path / "worker_journal.jsonl")
    assert (
        journal.lookup(
            thread_id="t",
            request_hash=request_fingerprint("做事"),
            task_hash=task_fingerprint(task),
            workspace_hash=workspace_fingerprint(_clean_summary()),
        )
        is None
    )


def _wave_contract() -> dict[str, Any]:
    """构造两波次的变更契约，供接口优先波次用例。"""
    return {
        "waves": [
            {
                "stage": 0,
                "files": ["src/a.py"],
                "modules": ["pkg.a"],
                "gate_tests": ["tests/test_a.py"],
            },
            {
                "stage": 1,
                "files": ["src/b.py"],
                "modules": ["pkg.b"],
                "gate_tests": ["tests/test_b.py"],
            },
        ],
        "affected_tests": ["tests/test_a.py"],
    }


def _wave_tasks() -> list[dict[str, Any]]:
    """生成分属 stage 0/1 的两个 implement 任务。"""
    first = _task("a", role="implement", write_scope=["src/a.py"])
    first["stage"] = 0
    second = _task("b", role="implement", write_scope=["src/b.py"])
    second["stage"] = 1
    return [first, second]


def _wave_node(monkeypatch, gate_status: str):
    """装配波次用例的调度节点：假合并、假 gate 与占位 runner。"""
    async def fake_merge(sandbox, root, records, *, allow_overlap=False):  # noqa: ANN001
        """假原子合并：所有记录都返回成功。"""
        return {record["task_id"]: (True, "", ["snap"]) for record in records}

    monkeypatch.setattr(
        "ubismart.orchestrator.merge_queue.merge_implement_patches_atomic",
        fake_merge,
    )

    class _GateResult:
        """可配置状态的 gate 结果桩，供波次 gate 用例。"""
        status = gate_status

    monkeypatch.setattr(
        scheduler_runtime,
        "run_verification",
        lambda *args, **kwargs: _GateResult(),
    )

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """立即成功的 worker，供波次用例驱动。"""
        return _result(task)

    return make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            deep_workflows_enabled=True,
            interface_first_writes=True,
            orchestrator_max_concurrent_workers=1,
            orchestrator_incremental_merge=False,
            orchestrator_task_retries=0,
        ),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )


def test_interface_first_waves_run_gate_between_stages(monkeypatch) -> None:
    """接口优先波次之间跑 gate：首波 pass；末波由主图 verify 兜底标 skipped。"""
    node = _wave_node(monkeypatch, "ok")
    out = asyncio.run(
        node(
            {
                **_state(_wave_tasks()),
                "change_contract": _wave_contract(),
            },
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["task_status"] == {"a": "success", "b": "success"}
    assert [item["stage"] for item in out["wave_gates"]] == [0, 1]
    # 第一波跑 gate；最后一波由主图 verify 兜底，标记 skipped。
    assert [item["status"] for item in out["wave_gates"]] == [
        "passed",
        "skipped",
    ]


def test_failed_wave_gate_blocks_later_stages(monkeypatch) -> None:
    """gate 失败即停止后续波次：已完成的保留，后续任务被 blocked 并给出原因。"""
    node = _wave_node(monkeypatch, "failed")
    out = asyncio.run(
        node(
            {
                **_state(_wave_tasks()),
                "change_contract": _wave_contract(),
            },
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["task_status"]["a"] == "success"
    assert out["task_status"]["b"] == "blocked"
    assert out["wave_gates"][0]["status"] == "failed"
    assert "停止后续波次" in out["tasks"][1]["blocked_reason"]


def test_readonly_task_runs_while_a_wave_gate_is_waiting(monkeypatch) -> None:
    """gate 验证在后台阻塞时，不占用并发槽，后置只读任务仍能并行启动。"""
    gate_started = threading.Event()
    gate_release = threading.Event()

    class _GateResult:
        """状态恒为 ok 的 gate 结果桩。"""
        status = "ok"

    def blocking_verify(*_args, **_kwargs):  # noqa: ANN002, ANN003
        """阻塞式验证：置位已启动并等待释放，验证 gate 不占并发槽。"""
        gate_started.set()
        gate_release.wait(5.0)
        return _GateResult()

    async def fake_merge(sandbox, root, records, *, allow_overlap=False):  # noqa: ANN001
        """假原子合并：所有记录都返回成功。"""
        return {record["task_id"]: (True, "", ["snap"]) for record in records}

    monkeypatch.setattr(
        "ubismart.orchestrator.merge_queue.merge_implement_patches_atomic",
        fake_merge,
    )
    monkeypatch.setattr(
        scheduler_runtime, "run_verification", blocking_verify
    )
    explore_started = asyncio.Event()

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """e2 启动时置位事件，其余直接成功。"""
        if str(task["id"]) == "e2":
            explore_started.set()
        return _result(task)

    tasks = _wave_tasks()
    explore = _task("e2", role="explore", deps=["a"])
    explore["stage"] = 1
    tasks.append(explore)
    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            deep_workflows_enabled=True,
            interface_first_writes=True,
            orchestrator_max_concurrent_workers=2,
            orchestrator_incremental_merge=False,
            orchestrator_task_retries=0,
            orchestrator_gate_timeout_s=5,
        ),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )

    async def scenario() -> dict[str, Any]:
        """启动节点、等 gate 与 e2 启动后释放 gate 并返回结果。"""
        task = asyncio.create_task(
            node(
                {
                    **_state(tasks),
                    "change_contract": _wave_contract(),
                },
                {"configurable": {"thread_id": "t"}},
            )
        )
        await asyncio.wait_for(
            asyncio.to_thread(gate_started.wait, 2.0), timeout=3.0
        )
        # gate 还在等待；后置只读任务应已启动。
        await asyncio.wait_for(explore_started.wait(), timeout=2.0)
        gate_release.set()
        return await task

    out = asyncio.run(scenario())

    assert out["task_status"]["e2"] == "success"
    assert out["task_status"]["b"] == "success"


def test_gate_timeout_blocks_later_stages(monkeypatch) -> None:
    """gate 验证超时按失败处理：标记 reason 含“超时”，并阻塞后续波次。"""
    async def fake_merge(sandbox, root, records, *, allow_overlap=False):  # noqa: ANN001
        """假原子合并：所有记录都返回成功。"""
        return {record["task_id"]: (True, "", ["snap"]) for record in records}

    monkeypatch.setattr(
        "ubismart.orchestrator.merge_queue.merge_implement_patches_atomic",
        fake_merge,
    )

    def slow_verify(*_args, **_kwargs):  # noqa: ANN002, ANN003
        """睡眠超过 gate 超时的验证桩，用于触发超时失败。"""
        time.sleep(0.5)
        class _Result:
            """状态恒为 ok 的验证结果桩。"""
            status = "ok"
        return _Result()

    monkeypatch.setattr(
        scheduler_runtime, "run_verification", slow_verify
    )

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """立即成功的 worker。"""
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            deep_workflows_enabled=True,
            interface_first_writes=True,
            orchestrator_max_concurrent_workers=1,
            orchestrator_incremental_merge=False,
            orchestrator_task_retries=0,
            orchestrator_gate_timeout_s=0.1,
        ),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            {
                **_state(_wave_tasks()),
                "change_contract": _wave_contract(),
            },
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["wave_gates"][0]["status"] == "failed"
    assert "超时" in out["wave_gates"][0]["reason"]
    assert out["task_status"]["b"] == "blocked"


def test_gate_wait_is_interrupted_by_user_cancel(monkeypatch) -> None:
    """用户在 gate 等待中取消，应立即结束等待并把 gate 标 cancelled。"""
    async def fake_merge(sandbox, root, records, *, allow_overlap=False):  # noqa: ANN001
        """假原子合并：所有记录都返回成功。"""
        return {record["task_id"]: (True, "", ["snap"]) for record in records}

    monkeypatch.setattr(
        "ubismart.orchestrator.merge_queue.merge_implement_patches_atomic",
        fake_merge,
    )
    started = threading.Event()

    def slow_verify(*_args, **_kwargs):  # noqa: ANN002, ANN003
        """慢验证并置位已启动，供用户取消期间中断等待。"""
        started.set()
        time.sleep(0.6)
        class _Result:
            """状态恒为 ok 的验证结果桩。"""
            status = "ok"
        return _Result()

    monkeypatch.setattr(
        scheduler_runtime, "run_verification", slow_verify
    )
    steering = SteeringController()

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """立即成功的 worker。"""
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            deep_workflows_enabled=True,
            interface_first_writes=True,
            orchestrator_max_concurrent_workers=1,
            orchestrator_incremental_merge=False,
            orchestrator_task_retries=0,
            orchestrator_gate_timeout_s=5,
        ),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=steering,
    )

    async def scenario() -> dict[str, Any]:
        """启动节点、等 gate 开始后提交 cancel 并返回结果。"""
        task = asyncio.create_task(
            node(
                {
                    **_state(_wave_tasks()),
                    "change_contract": _wave_contract(),
                },
                {"configurable": {"thread_id": "t"}},
            )
        )
        await asyncio.to_thread(started.wait, 2)
        steering.submit("t", SteeringCommand(action="cancel"))
        return await task

    out = asyncio.run(scenario())
    assert out["wave_gates"][0]["status"] == "cancelled"
    assert out["task_status"]["b"] == "blocked"


def test_patch_review_timeout_does_not_block_merge(monkeypatch) -> None:
    """补丁评审超时不应阻塞合并：评审是辅助，不能卡住主流程。"""
    async def fake_merge(sandbox, root, records, *, allow_overlap=False):  # noqa: ANN001
        """假原子合并：所有记录都返回成功。"""
        return {record["task_id"]: (True, "", ["snap"]) for record in records}

    monkeypatch.setattr(
        "ubismart.orchestrator.merge_queue.merge_implement_patches_atomic",
        fake_merge,
    )

    async def fake_read(self, record):  # noqa: ANN001
        """返回固定补丁文本，替代真实读取。"""
        return "diff --git a/a.py b/a.py\n"

    monkeypatch.setattr(
        scheduler_runtime.SchedulerRun, "_read_patch_text", fake_read
    )

    async def slow_review(*_args, **_kwargs):  # noqa: ANN002, ANN003
        """睡眠超过评审超时的评审器，验证不阻塞合并。"""
        await asyncio.sleep(0.5)
        return {"issues": []}

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """为 implement 返回带 patch_path 的成功结果。"""
        return _result(task, patch_path=f"/ws/{task['id']}.patch")

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_patch_review=True,
            orchestrator_patch_review_timeout_s=0.1,
            orchestrator_incremental_merge=False,
        ),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
        patch_reviewer=slow_review,
    )
    out = asyncio.run(
        node(
            _state([_task("i1", role="implement", write_scope=["a.py"])]),
            {"configurable": {"thread_id": "t"}},
        )
    )
    assert out["task_status"]["i1"] == "success"


def test_gate_without_tests_is_skipped(monkeypatch) -> None:
    """波次没声明 gate_tests 时直接跳过验证，不应无谓启动 run_verification。"""
    async def fake_merge(sandbox, root, records, *, allow_overlap=False):  # noqa: ANN001
        """假原子合并：所有记录都返回成功。"""
        return {record["task_id"]: (True, "", ["snap"]) for record in records}

    monkeypatch.setattr(
        "ubismart.orchestrator.merge_queue.merge_implement_patches_atomic",
        fake_merge,
    )

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        """哨兵验证：没有 gate_tests 时被调用即失败。"""
        raise AssertionError("没有 gate_tests 时不应跑验证")

    monkeypatch.setattr(scheduler_runtime, "run_verification", boom)

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """立即成功的 worker。"""
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            deep_workflows_enabled=True,
            interface_first_writes=True,
            orchestrator_max_concurrent_workers=1,
            orchestrator_incremental_merge=False,
            orchestrator_task_retries=0,
        ),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    contract = {
        "waves": [
            {"stage": 0, "files": ["src/a.py"], "gate_tests": []},
            {"stage": 1, "files": ["src/b.py"], "gate_tests": []},
        ],
        "affected_tests": [],
    }
    out = asyncio.run(
        node(
            {
                **_state(_wave_tasks()),
                "change_contract": contract,
            },
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["task_status"] == {"a": "success", "b": "success"}
    assert [item["status"] for item in out["wave_gates"]] == [
        "skipped",
        "skipped",
    ]


def _incremental_hooks(monkeypatch):
    """替换合并与补丁路径探测，记录增量合并批次与顺序。"""
    batches: list[list[str]] = []
    # 用递增序号而不是时间戳：CI 满载时 time.monotonic() 的粒度会让
    # 先后发生的两个事件取到同一个值，严格比较会随机失败。
    timeline: dict[str, int] = {}
    order = itertools.count()
    first_merge = asyncio.Event()

    async def fake_merge(sandbox, root, records, *, allow_overlap=False):  # noqa: ANN001
        """记录合并批次与首次合并序号，并置位事件。"""
        batches.append([str(record["task_id"]) for record in records])
        timeline.setdefault("first_merge_at", next(order))
        first_merge.set()
        return {
            record["task_id"]: (True, "", ["snap"]) for record in records
        }

    def fake_preflight(sandbox, patch_path, root):  # noqa: ANN001
        """按补丁名返回路径；unknown 之类返回解析失败。"""
        name = patch_path.rsplit("/", 1)[-1].removesuffix(".patch")
        if name == "unknown":
            return [], "无法解析补丁路径"
        return [f"{name}.py"], ""

    monkeypatch.setattr(
        "ubismart.orchestrator.merge_queue.merge_implement_patches_atomic",
        fake_merge,
    )
    monkeypatch.setattr(
        scheduler_runtime, "preflight_patch_paths", fake_preflight
    )
    return batches, timeline, order, first_merge


def test_disjoint_completed_implement_merges_while_another_is_in_flight(
    monkeypatch,
) -> None:
    """改动互不相交时，已完成的 implement 可在另一个还在跑时先增量合并。"""
    batches, timeline, order, first_merge = _incremental_hooks(monkeypatch)

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """i2 等待首次合并完成、i1 快速完成，验证增量合并。"""
        task_id = str(task["id"])
        if task_id == "i2":
            # i2 保持 in-flight，直到 i1 的增量合并发生。旧实现（等整批）
            # 会超时，随后 batches 断言会以“同一批”失败。
            try:
                await asyncio.wait_for(first_merge.wait(), timeout=15.0)
            except TimeoutError:
                pass
            timeline["i2_done_at"] = next(order)
        else:
            await asyncio.sleep(0.01)
        return _result(task, patch_path=f"/ws/{task_id}.patch")

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_max_concurrent_workers=2,
            orchestrator_incremental_merge=True,
        ),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state(
                [
                    _task("i1", role="implement", write_scope=["a.py"]),
                    _task("i2", role="implement", write_scope=["b.py"]),
                ]
            ),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert batches[0] == ["i1"]
    # 序号由 fake_merge 与 i2 runner 的执行顺序产生：i2 只有等到
    # first_merge 被 set 才会继续，因此这里的先后关系不依赖时钟精度。
    assert timeline["first_merge_at"] < timeline["i2_done_at"]
    assert out["task_status"] == {"i1": "success", "i2": "success"}
    assert out["merged_paths"] == ["i1.py", "i2.py"]
    assert {
        "tasks": ["i1"],
        "merged": ["i1"],
        "incremental": True,
    } in out["merge_batches"]
    assert all(
        "merge_wait_ms" in record
        for record in out["worker_results"]
        if record.get("role") == "implement" and record.get("merged")
    )


def test_shared_file_implement_still_waits_for_batch(monkeypatch) -> None:
    """两条补丁命中同一文件时必须整批等待，不能先合并其中一个。"""
    batches, timeline, order, _ = _incremental_hooks(monkeypatch)
    # 两条补丁都命中同一文件：增量必须整组等待。
    monkeypatch.setattr(
        scheduler_runtime,
        "preflight_patch_paths",
        lambda sandbox, patch_path, root: (["app/x.py"], ""),
    )

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """i2 较慢、i1 快速，验证共享文件整批等待。"""
        task_id = str(task["id"])
        if task_id == "i2":
            await asyncio.sleep(0.15)
            timeline["i2_done_at"] = next(order)
        else:
            await asyncio.sleep(0.01)
        return _result(task, patch_path=f"/ws/{task_id}.patch")

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_max_concurrent_workers=2,
            orchestrator_incremental_merge=True,
        ),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state(
                [
                    _task("i1", role="implement", write_scope=["app/x.py"]),
                    _task("i2", role="implement", write_scope=["app/x.py"]),
                ]
            ),
            {"configurable": {"thread_id": "t"}},
        )
    )

    # 共享文件必须整组等待，不能在 i2 还在跑时先合并 i1。
    assert batches == [["i1", "i2"]]
    assert timeline["first_merge_at"] >= timeline["i2_done_at"]
    assert out["task_status"] == {"i1": "success", "i2": "success"}


def test_unknown_patch_paths_fall_back_to_batch_flush(monkeypatch) -> None:
    """补丁路径解析失败时无法判相交，增量合并整体回退为整批 flush。"""
    batches, timeline, order, _ = _incremental_hooks(monkeypatch)

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """i2 较慢、i1 快速，验证无法判相交时整批回退。"""
        task_id = str(task["id"])
        if task_id == "i2":
            await asyncio.sleep(0.15)
            timeline["i2_done_at"] = next(order)
        else:
            await asyncio.sleep(0.01)
        return _result(task, patch_path=f"/ws/{task_id}.patch")

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_max_concurrent_workers=2,
            orchestrator_incremental_merge=True,
        ),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    # 让 i1 的补丁路径无法解析：增量必须整体回退。
    monkeypatch.setattr(
        scheduler_runtime,
        "preflight_patch_paths",
        lambda sandbox, patch_path, root: (
            ([], "无法解析补丁路径")
            if "i1.patch" in patch_path
            else (["i2.py"], "")
        ),
    )
    out = asyncio.run(
        node(
            _state(
                [
                    _task("i1", role="implement", write_scope=["a.py"]),
                    _task("i2", role="implement", write_scope=["b.py"]),
                ]
            ),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert batches == [["i1", "i2"]]
    assert timeline["first_merge_at"] >= timeline["i2_done_at"]
    assert out["task_status"] == {"i1": "success", "i2": "success"}


def _fake_seed_commit(monkeypatch, calls: list[int] | None = None):
    """替换种子提交生成，记录调用并返回固定 base-sha。"""
    calls = calls if calls is not None else []

    def fake(sandbox, root, excludes, settings):  # noqa: ANN001
        """记录调用并返回固定 base-sha 与路径。"""
        calls.append(1)
        return "", "", "base-sha", ["app/a.py"], 0

    monkeypatch.setattr(
        "ubismart.orchestrator.implement._create_seed_commit", fake
    )
    return calls


def test_sequential_stage_receives_baseline_paths(monkeypatch) -> None:
    """顺序写模式下，后一阶段的 worktree 以已合并基线为起点，而非重新播种工作区。"""
    seen: dict[str, Any] = {}

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录任务入参，验证后阶段收到 worktree_base。"""
        seen.update(task)
        return _result(task)

    _fake_seed_commit(monkeypatch)
    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_sequential_writes=True),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    state = _state(
        [
            _task("i0", role="implement", write_scope=["app/a.py"]),
            _task(
                "i1",
                role="implement",
                write_scope=["app/a.py"],
                deps=["i0"],
            ),
        ]
    )
    state["tasks"][0]["stage"] = 0
    state["tasks"][1]["stage"] = 1
    state["task_status"] = {"i0": "success", "i1": "pending"}
    state["merged_paths"] = ["app/a.py"]

    out = asyncio.run(node(state, {"configurable": {"thread_id": "t"}}))

    assert seen["worktree_base"] == "base-sha"
    assert "seed_from_workspace" not in seen
    assert out["merged_paths"] == ["app/a.py"]


def test_sequential_dependent_starts_after_a_partial_merge() -> None:
    """depends_mode=any 的下游可消费上游的 partial 结果并继续执行。"""
    ran: list[str] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录执行的任务 id，验证 depends_mode=any 可消费 partial。"""
        ran.append(str(task["id"]))
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_sequential_writes=True),
        steering=SteeringController(),
    )
    state = _state(
        [
            _task("i0", role="implement", write_scope=["app/a.py"]),
            {
                **_task(
                    "i1",
                    role="implement",
                    write_scope=["app/a.py"],
                    deps=["i0"],
                ),
                "stage": 1,
                "depends_mode": "any",
            },
        ]
    )
    state["tasks"][0]["stage"] = 0
    state["task_status"] = {"i0": "partial", "i1": "pending"}

    out = asyncio.run(node(state, {"configurable": {"thread_id": "t"}}))

    assert ran == ["i1"]
    assert out["task_status"]["i1"] == "success"


def test_fix_mode_worker_receives_baseline_paths(monkeypatch) -> None:
    """修复轮任务即使是 stage0，也必须基于本 run 已合并的改动，不能丢基线。"""
    seen: dict[str, Any] = {}

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录任务入参，验证修复轮仍收到合并基线。"""
        seen.update(task)
        return _result(task)

    _fake_seed_commit(monkeypatch)
    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_fix_rounds=1),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    state = _state(
        [_task("fix-1", role="implement", write_scope=["app/a.py"])]
    )
    state["orchestrator_fix_mode"] = True
    state["merged_paths"] = ["app/a.py"]

    out = asyncio.run(node(state, {"configurable": {"thread_id": "t"}}))

    # 修复轮的任务可能是 stage 0，但仍必须基于已合并改动。
    assert seen["worktree_base"] == "base-sha"
    assert "seed_from_workspace" not in seen
    assert out["merged_paths"] == ["app/a.py"]


def test_stage0_implement_after_a_merge_receives_baseline_paths(
    monkeypatch,
) -> None:
    """本 run 已合并过补丁后，晚启动的 stage0 implement 必须基于该基线。

    否则主工作区是脏的，`_git_ready(..., allow_dirty_paths=None)` 会把
    后续实现任务全部拒绝（默认并发 4、实现任务 5-6 个时必然发生）。
    """
    seen: dict[str, Any] = {}

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录任务入参，验证晚启动 stage0 收到合并基线。"""
        seen.update(task)
        return _result(task)

    _fake_seed_commit(monkeypatch)
    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    state = _state(
        [_task("i0", role="implement", write_scope=["app/b.py"])]
    )
    state["tasks"][0]["stage"] = 0
    state["merged_paths"] = ["app/a.py"]

    out = asyncio.run(
        node(state, {"configurable": {"thread_id": "t"}})
    )

    assert seen["worktree_base"] == "base-sha"
    assert "seed_from_workspace" not in seen
    assert out["merged_paths"] == ["app/a.py"]


def test_worktree_base_is_generated_once_for_a_batch(monkeypatch) -> None:
    """同一批 implement 共享一个 worktree 基线，种子提交只生成一次。"""
    seen: dict[str, str] = {}
    calls = _fake_seed_commit(monkeypatch)

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """按任务记录 worktree_base，验证整批共享一个基线。"""
        seen[str(task["id"])] = str(task.get("worktree_base") or "")
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_max_concurrent_workers=2),
        sandbox=object(),  # type: ignore[arg-type]
        root="/ws",
        steering=SteeringController(),
    )
    state = _state(
        [
            _task("i1", role="implement", write_scope=["app/a.py"]),
            _task("i2", role="implement", write_scope=["app/b.py"]),
        ]
    )
    state["merged_paths"] = ["app/old.py"]

    out = asyncio.run(
        node(state, {"configurable": {"thread_id": "t"}})
    )

    assert calls == [1]
    assert seen == {"i1": "base-sha", "i2": "base-sha"}
    assert out["worktree_base"] == "base-sha"


def test_repeat_action_breaker_is_scoped_by_task() -> None:
    """不同 worker 读同一文件/搜同一个词是正常并行，不能误判成死循环。"""

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """让不同任务重复同一搜索，验证不误判死循环。"""
        result = _result(task)
        result.tool_calls = [
            {"name": "search_code", "args": {"query": "same"}}
        ]
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_repeat_action_limit=2,
            orchestrator_max_concurrent_workers=2,
        ),
        steering=SteeringController(),
    )

    out = asyncio.run(
        node(
            _state([_task("a"), _task("b")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert not out.get("loop_abort")
    assert out["task_status"] == {"a": "success", "b": "success"}


def test_loop_abort_does_not_accept_new_proposals() -> None:
    """熔断后继续采纳 worker 提议，会让“已熔断”名不副实。"""

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """重复同一动作并提议新任务，验证熔断后不采纳。"""
        result = _result(task)
        result.tool_calls = [
            {"name": "search_code", "args": {"query": "same"}},
            {"name": "search_code", "args": {"query": "same"}},
        ]
        result.proposed_tasks = [
            {"role": "review", "goal": "补一轮审查", "inputs": []}
        ]
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_repeat_action_limit=2),
        steering=SteeringController(),
    )

    out = asyncio.run(
        node(
            _state([_task("a")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert out["loop_abort"]["task_id"] == "a"
    assert out["task_extensions_applied"] == []
    assert [task["id"] for task in out["tasks"]] == ["a"]


def test_orphan_worktrees_are_pruned_once_per_run(monkeypatch) -> None:
    """孤儿 worktree 每个 run 只清理一次：已带 pruned 标志的边界重入不再扫描。"""
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        "ubismart.orchestrator.implement.prune_orphan_worktrees",
        lambda *args: calls.append(args),
    )

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """立即成功的 worker，供孤儿 worktree 清理用例。"""
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_write_enabled=True),
        sandbox=object(),
        root="/ws",
        steering=SteeringController(),
    )
    config = {"configurable": {"thread_id": "t"}}

    first = asyncio.run(node(_state([_task("a")]), config))
    assert len(calls) == 1
    assert first["worktrees_pruned"] is True

    # 模拟 checkpoint 边界重入：状态里已带 pruned 标志，不应再扫一次。
    second_state = _state([_task("b")])
    second_state["worktrees_pruned"] = True
    second = asyncio.run(node(second_state, config))

    assert len(calls) == 1
    assert second["worktrees_pruned"] is True


def test_step_budget_stops_new_dispatch_and_reports_partial_result() -> None:
    """步数预算耗尽即停派发，剩余任务 blocked，并给出已完成清单的预算中止报告。"""
    ran: list[str] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录执行任务，验证步数预算耗尽后停派发。"""
        ran.append(str(task["id"]))
        return _result(task)

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            orchestrator_max_concurrent_workers=1,
            orchestrator_total_steps=1,
            orchestrator_total_tokens=0,
        ),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(
            _state([_task("a"), _task("b")]),
            {"configurable": {"thread_id": "t"}},
        )
    )

    assert ran == ["a"]
    assert out["task_status"]["a"] == "success"
    assert out["task_status"]["b"] == "blocked"
    assert out["budget_abort"]["reason"].startswith("预算耗尽")
    assert out["budget_abort"]["completed_tasks"] == ["a"]
    assert out["budget_snapshot"]["steps"] == 1


def test_model_max_tokens_is_clamped_to_remaining_parent_budget() -> None:
    """模型自报的 max_tokens 会被夹到父级剩余额度，不能超过总预算。"""
    seen: list[int | None] = []

    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """记录 max_tokens，验证被夹到父剩余预算。"""
        seen.append(task.get("max_tokens"))
        return _result(task)

    task = _task("a")
    task["max_tokens"] = 100_000
    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_total_tokens=3_000),
        steering=SteeringController(),
    )
    asyncio.run(
        node(_state([task]), {"configurable": {"thread_id": "t"}})
    )

    # 父预算只有 3000；模型写的 100000 必须被夹到父剩余额度，而不是原样下传。
    assert seen == [3_000]


def test_phase_gates_write_control_checkpoints(tmp_path) -> None:
    """开启阶段门时，每个阶段通过后写一份控制检查点到磁盘。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """每个任务耗 100 token，验证阶段门写检查点。"""
        result = _result(task)
        result.input_tokens = 100
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            audit_dir=str(tmp_path),
            orchestrator_total_tokens=100_000,
        ),
        steering=SteeringController(),
    )
    state = _state(
        [
            _task("a"),
            {**_task("b", deps=["a"]), "stage": 1},
        ]
    )
    state["estimation_card"] = {"gate": {"phase_gates": True}}

    out = asyncio.run(node(state, {"configurable": {"thread_id": "t"}}))

    assert [item["stage"] for item in out["control_checkpoints"]] == [0, 1]
    assert all(
        item["status"] == "passed" for item in out["control_checkpoints"]
    )
    checkpoint_dir = tmp_path / "control_checkpoints"
    assert len(list(checkpoint_dir.rglob("*.json"))) == 2


def test_phase_budget_failure_blocks_later_stages(tmp_path) -> None:
    """某阶段超出分配额度即判该阶段失败，并阻塞后续阶段（前序产物保留）。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """每个任务耗 60k token，验证阶段超预算后阻塞后续。"""
        result = _result(task)
        result.input_tokens = 60_000
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(
            audit_dir=str(tmp_path),
            orchestrator_total_tokens=100_000,
        ),
        steering=SteeringController(),
    )
    state = _state(
        [
            _task("a"),
            {**_task("b", deps=["a"]), "stage": 1},
        ]
    )
    state["estimation_card"] = {"gate": {"phase_gates": True}}

    out = asyncio.run(node(state, {"configurable": {"thread_id": "t"}}))

    # 两阶段均分 100k → 每阶段 50k；stage 0 花了 60k，后一阶段必须停。
    assert out["task_status"]["b"] == "blocked"
    assert any(
        item["stage"] == 0 and item["status"] == "failed"
        for item in out["control_checkpoints"]
    )


def test_repeated_tool_action_trips_the_loop_breaker() -> None:
    """同一 (tool,args) 重复达到上限即熔断，并记录触发的工具与次数。"""
    async def runner(task: dict[str, Any], **_kwargs: Any) -> WorkerResult:
        """返回重复的同一工具调用，验证触发熔断。"""
        result = _result(task)
        result.tool_calls = [
            {"name": "search_code", "args": {"query": "x"}},
            {"name": "search_code", "args": {"query": "x"}},
        ]
        return result

    node = make_scheduler_node(
        worker_runner=runner,
        settings=_settings(orchestrator_repeat_action_limit=2),
        steering=SteeringController(),
    )
    out = asyncio.run(
        node(_state([_task("a")]), {"configurable": {"thread_id": "t"}})
    )

    assert out["loop_abort"]["tool"] == "search_code"
    assert out["loop_abort"]["count"] == 2
