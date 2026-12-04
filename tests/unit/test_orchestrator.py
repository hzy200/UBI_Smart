"""Phase 3A orchestrator：任务图校验、工作流选择、并发 dispatch、fan-in。

用假 LLM / 假 sandbox / 假 worker runner 驱动，不碰 WSL、不碰真实模型。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from langchain_core.messages import HumanMessage

from ubismart.config import Settings
from ubismart.orchestrator import plan as plan_module
from ubismart.orchestrator import scheduler_run as scheduler_runtime
from ubismart.orchestrator.contracts import (
    AcceptanceRule,
    TaskContract,
    TaskGraph,
    TaskSpec,
    WorkerResult,
    WorkflowDecision,
)
from ubismart.orchestrator.graph import (
    mark_blocked,
    ready_tasks,
    validate_proposals,
    validate_tasks,
)
from ubismart.orchestrator.implement import _safe_id
from ubismart.orchestrator.nodes import (
    _patch_paths,
    make_dispatch_node,
    make_extend_tasks_node,
    make_plan_tasks_node,
    make_route_after_dispatch,
    make_survey_node,
    make_synthesize_node,
    route_after_select,
    route_entry,
)
from ubismart.orchestrator.plan import (
    _filter_task_paths,
    _implement_repo_map,
    _salvage_task_graph,
)
from ubismart.orchestrator.plan_review import PlanReview
from ubismart.orchestrator.scheduler_plan import wire_implement_dependents
from ubismart.orchestrator.survey import compact_repo_summary
from ubismart.orchestrator.workers import make_worker_runner
from ubismart.orchestrator.workflow import (
    WorkflowPlan,
    _decision_from_plan,
    make_select_workflow_node,
    rule_workflow,
)
from ubismart.sandbox.wsl_exec import ExecResult
from ubismart.tools.artifacts import SubAgentArtifact


def _settings(**overrides) -> Settings:
    """构造测试用配置，默认开启编排并调小并发与上下文预算。"""
    values = {
        "orchestrator_enabled": True,
        "orchestrator_min_files": 30,
        "orchestrator_max_tasks": 6,
        "orchestrator_max_concurrent_workers": 4,
        "orchestrator_context_chars": 2_000,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


# ---------------- 任务图校验 ----------------


def test_valid_task_graph_is_preserved() -> None:
    """合法任务图原样保留，不触发降级也不产生错误。"""
    tasks, degraded, errors = validate_tasks(
        [
            TaskSpec(id="t1", role="explore", goal="定位实现"),
            TaskSpec(id="t2", role="test", goal="跑测试", depends_on=["t1"]),
            TaskSpec(id="t3", role="review", goal="审查风险", depends_on=["t1"]),
        ],
        request="改功能",
        max_tasks=6,
    )
    assert degraded is False and errors == []
    assert [t["id"] for t in tasks] == ["t1", "t2", "t3"]


def test_empty_or_invalid_graph_degrades_to_one_explore() -> None:
    """空图降级为一条 explore 任务，目标取原始请求。"""
    tasks, degraded, errors = validate_tasks([], request="改功能", max_tasks=6)
    assert degraded is True and errors
    assert tasks[0]["role"] == "explore"
    assert tasks[0]["goal"] == "改功能"


def test_duplicate_ids_are_rejected() -> None:
    """重复任务 id 导致整图降级，只保留一条 explore 兜底。"""
    tasks, degraded, _ = validate_tasks(
        [
            TaskSpec(id="t1", role="explore", goal="a"),
            TaskSpec(id="t1", role="explore", goal="b"),
        ],
        request="r",
        max_tasks=6,
    )
    assert degraded is True
    assert len(tasks) == 1


def test_missing_dependency_is_rejected() -> None:
    """依赖指向不存在的任务时降级，并在错误里点明。"""
    _, degraded, errors = validate_tasks(
        [TaskSpec(id="t1", role="explore", goal="a", depends_on=["nope"])],
        request="r",
        max_tasks=6,
    )
    assert degraded is True
    assert any("不存在" in error for error in errors)


def test_cycle_is_rejected() -> None:
    """任务依赖成环时降级，并报出「环」。"""
    _, degraded, errors = validate_tasks(
        [
            TaskSpec(id="t1", role="explore", goal="a", depends_on=["t2"]),
            TaskSpec(id="t2", role="explore", goal="b", depends_on=["t1"]),
        ],
        request="r",
        max_tasks=6,
    )
    assert degraded is True
    assert any("环" in error for error in errors)


def test_readonly_role_with_write_scope_is_rejected() -> None:
    """只读角色声明 write_scope 属于越权，必须降级。"""
    _, degraded, errors = validate_tasks(
        [
            {
                "id": "t1",
                "role": "explore",
                "goal": "a",
                "write_scope": ["app/"],
            }
        ],
        request="r",
        max_tasks=6,
    )
    assert degraded is True
    assert any("write_scope" in error for error in errors)


def test_max_tasks_is_enforced() -> None:
    """超限不再静默截断：按“结构问题整图降级”的既有约定处理。"""
    tasks, degraded, errors = validate_tasks(
        [TaskSpec(id=f"t{i}", role="explore", goal=str(i)) for i in range(10)],
        request="r",
        max_tasks=3,
    )
    assert degraded is True
    assert any("超过上限" in error for error in errors)
    assert len(tasks) == 1
    assert tasks[0]["id"] == "explore-1"


def test_implement_requires_write_mode_and_scope() -> None:
    """implement 必须具备写模式与 write_scope；满足后正常通过。"""
    _, degraded, errors = validate_tasks(
        [TaskSpec(id="t1", role="implement", goal="改文件")],
        request="r",
        max_tasks=6,
    )
    assert degraded is True
    assert any("未启用写编排" in error or "write_scope" in error for error in errors)

    tasks, degraded, errors = validate_tasks(
        [
            TaskSpec(
                id="t1",
                role="implement",
                goal="改文件",
                write_scope=["app/a.py"],
            )
        ],
        request="r",
        max_tasks=6,
        allow_write=True,
    )
    assert degraded is False and errors == []
    assert tasks[0]["write_scope"] == ["app/a.py"]


def test_overlapping_write_scopes_are_rejected() -> None:
    """并行 implement 的写范围重叠会导致竞态，默认拒绝。"""
    _, degraded, errors = validate_tasks(
        [
            TaskSpec(id="t1", role="implement", goal="a", write_scope=["app/"]),
            TaskSpec(
                id="t2", role="implement", goal="b", write_scope=["app/a.py"]
            ),
        ],
        request="r",
        max_tasks=6,
        allow_write=True,
    )
    assert degraded is True
    assert any("写范围重叠" in error for error in errors)


def test_overlapping_write_scopes_are_allowed_for_three_way_merge() -> None:
    """显式允许重叠（三方合并）时，写范围重叠不再降级。"""
    tasks, degraded, errors = validate_tasks(
        [
            TaskSpec(id="t1", role="implement", goal="a", write_scope=["app/"]),
            TaskSpec(
                id="t2", role="implement", goal="b", write_scope=["app/a.py"]
            ),
        ],
        request="r",
        max_tasks=6,
        allow_write=True,
        allow_overlap=True,
    )
    assert degraded is False
    assert errors == []
    assert len(tasks) == 2


def test_implement_tasks_cannot_depend_on_each_other() -> None:
    """默认并行写模式下 implement 任务之间不允许互相依赖。"""
    _, degraded, errors = validate_tasks(
        [
            TaskSpec(id="t1", role="implement", goal="a", write_scope=["a/"]),
            TaskSpec(
                id="t2",
                role="implement",
                goal="b",
                write_scope=["b/"],
                depends_on=["t1"],
            ),
        ],
        request="r",
        max_tasks=6,
        allow_write=True,
    )
    assert degraded is True
    assert any("不能互相依赖" in error for error in errors)


def test_sequential_implement_wave_can_depend_on_lower_stage() -> None:
    """顺序写波次中，后一波 implement 可依赖更低 stage 的前序任务。"""
    tasks, degraded, errors = validate_tasks(
        [
            TaskSpec(
                id="a",
                role="implement",
                goal="先重构",
                write_scope=["app/x.py"],
                stage=0,
            ),
            TaskSpec(
                id="b",
                role="implement",
                goal="再加功能",
                write_scope=["app/x.py"],
                depends_on=["a"],
                stage=1,
            ),
        ],
        request="r",
        max_tasks=6,
        allow_write=True,
        allow_sequential_write=True,
        max_write_stages=2,
    )

    assert degraded is False, errors
    assert [task["id"] for task in tasks] == ["a", "b"]


def test_sequential_implement_dependency_forces_any_mode() -> None:
    """顺序写依赖统一改成 depends_mode=any：前序产出即可消费。"""
    tasks, degraded, errors = validate_tasks(
        [
            TaskSpec(
                id="a",
                role="implement",
                goal="先",
                write_scope=["app/x.py"],
                stage=0,
            ),
            TaskSpec(
                id="b",
                role="implement",
                goal="后",
                write_scope=["app/x.py"],
                depends_on=["a"],
                depends_mode="full",
                stage=1,
            ),
        ],
        request="r",
        max_tasks=6,
        allow_write=True,
        allow_sequential_write=True,
        max_write_stages=2,
    )

    assert degraded is False, errors
    assert tasks[1]["depends_mode"] == "any"


def test_same_stage_implement_dependency_is_rejected() -> None:
    """同 stage 内 implement 不能互相依赖（stage 必须严格更小）。"""
    _, degraded, errors = validate_tasks(
        [
            TaskSpec(
                id="a",
                role="implement",
                goal="a",
                write_scope=["app/a.py"],
                stage=0,
            ),
            TaskSpec(
                id="b",
                role="implement",
                goal="b",
                write_scope=["app/b.py"],
                depends_on=["a"],
                stage=0,
            ),
        ],
        request="r",
        max_tasks=6,
        allow_write=True,
        allow_sequential_write=True,
        max_write_stages=2,
    )

    assert degraded is True
    assert any("stage 必须严格更小" in error for error in errors)


def test_same_stage_overlap_still_rejected_with_sequential_writes() -> None:
    """顺序写开启也不能让同 stage 的写范围重叠。"""
    _, degraded, errors = validate_tasks(
        [
            TaskSpec(
                id="a",
                role="implement",
                goal="a",
                write_scope=["app/x.py"],
                stage=0,
            ),
            TaskSpec(
                id="b",
                role="implement",
                goal="b",
                write_scope=["app/x.py"],
                stage=0,
            ),
        ],
        request="r",
        max_tasks=6,
        allow_write=True,
        allow_sequential_write=True,
        max_write_stages=2,
    )

    assert degraded is True
    assert any("写范围重叠" in error for error in errors)


def test_implement_stage_over_limit_is_rejected() -> None:
    """stage 超过写波次上限时降级。"""
    _, degraded, errors = validate_tasks(
        [
            TaskSpec(
                id="a",
                role="implement",
                goal="a",
                write_scope=["app/a.py"],
                stage=3,
            )
        ],
        request="r",
        max_tasks=6,
        allow_write=True,
        allow_sequential_write=True,
        max_write_stages=2,
    )

    assert degraded is True
    assert any("超过写波次上限" in error for error in errors)


def test_readonly_role_cannot_declare_write_scope() -> None:
    """review 角色声明 write_scope 被拒，错误里点明只读角色。"""
    _, degraded, errors = validate_tasks(
        [TaskSpec(id="t1", role="review", goal="看", write_scope=["app/"])],
        request="r",
        max_tasks=6,
    )
    assert degraded is True
    assert any("只读角色" in error for error in errors)


def test_validate_proposals_accepts_read_only_and_assigns_ids() -> None:
    """worker 提议的只读任务被采纳，自动分配 ext-N id 与默认依赖模式。"""
    existing = [{"id": "t1", "role": "explore", "goal": "定位"}]

    accepted, errors = validate_proposals(
        [
            {
                "role": "review",
                "goal": "检查错误处理",
                "inputs": ["app/a.py"],
                "write_scope": [],
            }
        ],
        existing=existing,
        max_total=6,
    )

    assert errors == []
    assert accepted[0]["id"] == "ext-1"
    assert accepted[0]["role"] == "review"
    assert accepted[0]["write_scope"] == []
    assert accepted[0]["depends_mode"] == "full"


def test_validate_proposals_rejects_unsafe_or_duplicate_items() -> None:
    """非只读、重复、空 goal、带 write_scope、依赖不存在等提议全部拒绝。"""
    existing = [{"id": "t1", "role": "explore", "goal": "定位入口"}]

    accepted, errors = validate_proposals(
        [
            {"role": "implement", "goal": "改文件"},
            {"role": "explore", "goal": "定位入口"},
            {"role": "explore", "goal": ""},
            {"role": "review", "goal": "检查", "write_scope": ["app/a.py"]},
            {"role": "review", "goal": "依赖不存在", "depends_on": ["nope"]},
        ],
        existing=existing,
        max_total=6,
    )

    assert accepted == []
    joined = "；".join(errors)
    assert "非只读" in joined
    assert "重复" in joined
    assert "空 goal" in joined
    assert "write_scope" in joined
    assert "不存在的 id" in joined


def test_validate_proposals_enforces_the_total_task_cap() -> None:
    """提议总数受全局上限约束，超出部分拒绝并报「总上限」。"""
    existing = [{"id": "t1", "role": "explore", "goal": "一"}]

    accepted, errors = validate_proposals(
        [
            {"role": "explore", "goal": "二"},
            {"role": "explore", "goal": "三"},
        ],
        existing=existing,
        max_total=2,
    )

    assert len(accepted) == 1
    assert any("总上限" in error for error in errors)


def test_validate_proposals_can_depend_on_an_earlier_proposal() -> None:
    """依赖只能指向已存在的任务或本轮更早被接受的提议，天然排除环。"""
    existing = [{"id": "t1", "role": "explore", "goal": "一"}]

    accepted, errors = validate_proposals(
        [
            {"role": "explore", "goal": "甲"},
            {"role": "explore", "goal": "乙", "depends_on": ["ext-1"]},
        ],
        existing=existing,
        max_total=6,
    )

    assert errors == []
    assert [task["id"] for task in accepted] == ["ext-1", "ext-2"]
    assert accepted[1]["depends_on"] == ["ext-1"]


def test_extend_tasks_adds_valid_proposals_and_skips_failed_workers() -> None:
    """扩展节点采纳成功 worker 的合法提议，跳过失败 worker，且不重复采纳。"""
    node = make_extend_tasks_node(_settings())
    state = {
        "tasks": [{"id": "t1", "role": "explore", "goal": "定位"}],
        "task_status": {"t1": "success"},
        "worker_results": [
            {
                "task_id": "t1",
                "role": "explore",
                "status": "success",
                "proposed_tasks": [
                    {"role": "review", "goal": "检查边界"},
                    {"role": "implement", "goal": "改文件"},
                ],
            },
            {
                "task_id": "t2",
                "role": "explore",
                "status": "failed",
                "proposed_tasks": [{"role": "review", "goal": "不该被采纳"}],
            },
        ],
        "task_extensions_seen": 0,
    }

    out = node(state, None)

    assert [task["id"] for task in out["tasks"]] == ["t1", "ext-1"]
    assert out["task_status"]["ext-1"] == "pending"
    assert out["task_extensions_seen"] == 2
    assert any("非只读" in error for error in out["task_extension_errors"])
    assert all(
        task["goal"] != "不该被采纳" for task in out["tasks"]
    )

    # 没有新的 worker_results：不重复采纳
    state.update(out)
    again = node(state, None)
    assert [task["id"] for task in again["tasks"]] == ["t1", "ext-1"]


def test_ready_and_blocked_propagation() -> None:
    """失败会沿依赖链向后传播 blocked，且不再有可执行任务。"""
    tasks = [
        {"id": "t1", "depends_on": []},
        {"id": "t2", "depends_on": ["t1"]},
        {"id": "t3", "depends_on": ["t2"]},
    ]
    status = {"t1": "failed", "t2": "pending", "t3": "pending"}
    assert ready_tasks(tasks, status) == []
    blocked = mark_blocked(tasks, status)
    assert blocked["t2"] == "blocked"
    assert blocked["t3"] == "blocked"


def test_wire_implement_dependents_unions_existing_deps() -> None:
    """fan-in 时给下游补上全部 implement 依赖（去重），并放宽为 any。"""
    tasks = [
        {"id": "e", "role": "explore", "depends_on": []},
        {"id": "i1", "role": "implement", "depends_on": []},
        {"id": "i2", "role": "implement", "depends_on": []},
        {
            "id": "review",
            "role": "review",
            "depends_on": ["e"],
            "depends_mode": "full",
        },
    ]

    wire_implement_dependents(tasks)

    # 既有的 explore 依赖保留，implement 全部补上；重复时不追加。
    assert tasks[3]["depends_on"] == ["e", "i1", "i2"]
    assert tasks[3]["depends_mode"] == "any"


def test_partial_dependency_also_blocks_dependents() -> None:
    """默认 full 依赖下，依赖处于 partial 也视为阻塞。"""
    tasks = [
        {"id": "t1", "depends_on": []},
        {"id": "t2", "depends_on": ["t1"]},
    ]
    blocked = mark_blocked(tasks, {"t1": "partial", "t2": "pending"})
    assert blocked["t2"] == "blocked"


def test_partial_dependency_is_consumable_with_any_mode() -> None:
    """review/test 只需要依赖的产出，不该因为对方没通过完整验证就饿死。"""
    tasks = [
        {"id": "t1", "depends_on": []},
        {
            "id": "t2",
            "role": "review",
            "depends_on": ["t1"],
            "depends_mode": "any",
        },
    ]
    status = {"t1": "partial", "t2": "pending"}

    assert ready_tasks(tasks, status) == [tasks[1]]
    assert mark_blocked(tasks, status)["t2"] == "pending"


def test_any_mode_does_not_consume_a_failed_dependency() -> None:
    """any 模式能消费 partial，但不能消费 failed。"""
    tasks = [
        {"id": "t1", "depends_on": []},
        {
            "id": "t2",
            "role": "review",
            "depends_on": ["t1"],
            "depends_mode": "any",
        },
    ]
    status = {"t1": "failed", "t2": "pending"}

    assert ready_tasks(tasks, status) == []
    assert mark_blocked(tasks, status)["t2"] == "blocked"


def test_validate_tasks_keeps_depends_mode_and_rejects_it_for_implement() -> None:
    """只读任务可保留 depends_mode=any；implement 必须 full，否则降级。"""
    tasks, degraded, errors = validate_tasks(
        [
            TaskSpec(
                id="r1",
                role="review",
                goal="审查",
                depends_mode="any",
            )
        ],
        request="做事",
        max_tasks=6,
    )
    assert degraded is False
    assert tasks[0]["depends_mode"] == "any"

    _, degraded, errors = validate_tasks(
        [
            TaskSpec(
                id="i1",
                role="implement",
                goal="改",
                write_scope=["app/a.py"],
                depends_mode="any",
            )
        ],
        request="做事",
        max_tasks=6,
        allow_write=True,
    )
    assert degraded is True
    assert any("depends_mode 必须是 full" in error for error in errors)


# ---------------- 工作流选择 ----------------


class _Structured:
    """结构化输出桩：返回固定结果或抛指定异常，并记录调用次数。"""

    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        """保存预设结果或异常，供假结构化模型返回。"""
        self.result = result
        self.error = error
        self.calls = 0

    def with_retry(self, **_kwargs: Any) -> _Structured:
        """返回自身；该桩不支持重试配置。"""
        return self

    async def ainvoke(self, messages: Any, config: Any = None) -> Any:
        """记录调用次数后返回预设结果或抛出预设异常。"""
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.result


class _StructuredLLM:
    """假 LLM：`with_structured_output` 始终返回同一个结构化桩。"""

    def __init__(self, structured: _Structured) -> None:
        """保存结构化桩，供 with_structured_output 复用。"""
        self.structured = structured

    def with_structured_output(self, schema: Any, **_kwargs: Any) -> _Structured:
        """忽略 schema，固定返回同一个结构化桩。"""
        self.schema = schema
        return self.structured


class _SequenceStructured:
    """按调用顺序依次返回结果；用尽后重复最后一个（用于测试重试/修复）。"""

    def __init__(self, results: list[Any]) -> None:
        """复制结果序列并重置调用计数。"""
        self.results = list(results)
        self.calls = 0

    def with_retry(self, **_kwargs: Any) -> _SequenceStructured:
        """返回自身；该桩不支持重试配置。"""
        return self

    async def ainvoke(self, messages: Any, config: Any = None) -> Any:
        """按调用顺序返回结果，用尽后重复最后一个。"""
        index = min(self.calls, len(self.results) - 1)
        self.calls += 1
        return self.results[index]


def _run(coro):
    """在同步测试里驱动协程并返回其结果。"""
    return asyncio.run(coro)


def test_rule_workflow_small_repo_is_direct() -> None:
    """文件数低于编排门槛的小仓库走 direct。"""
    decision = rule_workflow("改一下", {"file_count": 10}, _settings())
    assert decision is not None
    assert decision.workflow == "direct"


def test_rule_workflow_multiple_deliverables_is_parallel() -> None:
    """请求里出现多个交付物、且无写需求时选择并行只读。"""
    decision = rule_workflow(
        "同时修好折扣和报表，并分别补测试", {"file_count": 50}, _settings()
    )
    assert decision is not None
    assert decision.workflow == "parallel_readonly"


def test_rule_workflow_ambiguous_returns_none() -> None:
    """规则无法判断时返回 None，交由 LLM 决策。"""
    assert rule_workflow("改一下", {"file_count": 50}, _settings()) is None


def test_rule_workflow_write_available_selects_implement_template() -> None:
    """写编排可用且请求涉及多模块改动时，规则直接选写模板。"""
    decision = rule_workflow(
        "同时改折扣和审计两个模块",
        {"file_count": 50},
        _settings(orchestrator_write_enabled=True),
        write_available=True,
    )
    assert decision is not None
    assert decision.workflow == "orchestrated_implement"


def test_write_workflow_is_downgraded_when_write_is_unavailable() -> None:
    """模型选了写模板但写不可用（无 git 等）时，降级为并行只读。"""
    structured = _Structured(
        WorkflowDecision(
            workflow="orchestrated_implement", reason="模型选择写模板"
        )
    )
    node = make_select_workflow_node(
        _StructuredLLM(structured), _settings(orchestrator_write_enabled=True)
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="把这个功能做完")],
                "repo_summary": {"file_count": 50, "git": False},
            },
            None,
        )
    )
    assert out["workflow"] == "parallel_readonly"


def test_select_workflow_uses_llm_when_rules_are_ambiguous() -> None:
    """规则无结论时调用一次 LLM，并采纳其工作流与理由。"""
    structured = _Structured(
        WorkflowDecision(workflow="parallel_readonly", reason="模型选择")
    )
    node = make_select_workflow_node(_StructuredLLM(structured), _settings())
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="把这个功能做完")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )
    assert out["workflow"] == "parallel_readonly"
    assert out["workflow_reason"] == "模型选择"
    assert structured.calls == 1


def test_workflow_plan_carries_scenario_suggestion() -> None:
    """计划的 scenario 建议被带到工作流决策上。"""
    decision, *_ = _decision_from_plan(
        WorkflowPlan(
            workflow="parallel_readonly",
            reason="模型选择",
            scenario="enterprise",
        )
    )
    assert decision is not None
    assert decision.scenario == "enterprise"


def test_select_workflow_refines_fallback_scenario_when_enabled() -> None:
    """开启 LLM 场景解析时，可把 fallback 场景精修为模型判断的场景。"""
    structured = _Structured(
        WorkflowPlan(
            workflow="parallel_readonly",
            reason="模型选择",
            scenario="enterprise",
        )
    )
    node = make_select_workflow_node(
        _StructuredLLM(structured), _settings(scenario_llm_resolve=True)
    )

    out = _run(
        node(
            {
                "messages": [HumanMessage(content="把这个功能做完")],
                "repo_summary": {"file_count": 50},
                "scenario": "general",
                "scenario_source": "fallback",
            },
            None,
        )
    )

    assert out["scenario"] == "enterprise"
    assert out["scenario_source"] == "llm"


def test_select_workflow_does_not_override_explicit_scenario() -> None:
    """用户显式指定的场景不覆盖，状态里也不写回 scenario。"""
    structured = _Structured(
        WorkflowPlan(
            workflow="parallel_readonly",
            reason="模型选择",
            scenario="enterprise",
        )
    )
    node = make_select_workflow_node(
        _StructuredLLM(structured), _settings(scenario_llm_resolve=True)
    )

    out = _run(
        node(
            {
                "messages": [HumanMessage(content="把这个功能做完")],
                "repo_summary": {"file_count": 50},
                "scenario": "research",
                "scenario_source": "user",
            },
            None,
        )
    )

    assert "scenario" not in out


def test_select_workflow_uses_dynamic_architecture_plan() -> None:
    """有跨模块变更契约时，直接采用架构波次计划，不再调用 LLM。"""
    structured = _Structured(None)
    contract = {
        "waves": [
            {"stage": 0, "files": ["pkg/core.py"], "modules": ["pkg.core"]},
            {"stage": 1, "files": ["pkg/api.py"], "modules": ["pkg.api"]},
        ],
        "affected_tests": ["tests/test_core.py"],
        "affected_modules": ["pkg.core", "pkg.api"],
    }
    node = make_select_workflow_node(
        _StructuredLLM(structured),
        _settings(
            deep_workflows_enabled=True,
            orchestrator_write_enabled=True,
        ),
        allow_write=True,
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="把 run 改名并改调用方")],
                "repo_summary": {
                    "file_count": 50,
                    "git": True,
                    "git_root": True,
                    "git_clean": True,
                    "change_contract": contract,
                },
            },
            None,
        )
    )

    assert out["workflow"] == "architecture_change"
    assert structured.calls == 0
    implements = [
        task
        for task in out["prefetched_tasks"]
        if task["role"] == "implement"
    ]
    assert [task["stage"] for task in implements] == [0, 1]


def test_select_workflow_collapses_serial_parallel_plan_to_direct() -> None:
    """模型给的「并行」计划其实是串行链时，收敛为 direct（并行无收益）。"""
    plan = WorkflowPlan(
        workflow="parallel_readonly",
        reason="模型选择并行",
        tasks=[
            TaskSpec(id="t1", role="explore", goal="定位入口"),
            TaskSpec(
                id="t2",
                role="explore",
                goal="基于定位结果看实现",
                depends_on=["t1"],
            ),
        ],
    )
    node = make_select_workflow_node(
        _StructuredLLM(_Structured(plan)), _settings()
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="把这个功能做完")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )

    assert out["workflow"] == "direct"
    assert "并行收益不足" in out["workflow_reason"]
    assert out["prefetched_tasks"] == []


def test_select_workflow_keeps_independent_parallel_plan() -> None:
    """真正相互独立的任务保留并行计划，并按序预置任务。"""
    plan = WorkflowPlan(
        workflow="parallel_readonly",
        reason="模型选择并行",
        tasks=[
            TaskSpec(id="t1", role="explore", goal="看模块 A"),
            TaskSpec(id="t2", role="explore", goal="看模块 B"),
        ],
    )
    node = make_select_workflow_node(
        _StructuredLLM(_Structured(plan)), _settings()
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="把这个功能做完")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )

    assert out["workflow"] == "parallel_readonly"
    assert [task["id"] for task in out["prefetched_tasks"]] == ["t1", "t2"]


def test_select_workflow_falls_back_to_direct_on_llm_error() -> None:
    """LLM 报错时安全回退到 direct，不让编排卡死。"""
    structured = _Structured(error=RuntimeError("boom"))
    node = make_select_workflow_node(_StructuredLLM(structured), _settings())
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="把这个功能做完")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )
    assert out["workflow"] == "direct"


# ---------------- survey / plan / dispatch / synthesize ----------------


class _SurveySandbox:
    """按命令关键字返回脚手架的假沙箱，模拟 survey 阶段的探测输出。"""

    def __init__(
        self,
        settings: Settings,
        *,
        toplevel: str = "/ws",
        physical: str = "/ws",
        dirs: str = "app\ntests\n",
        files: str = "main.py\npyproject.toml\n",
    ) -> None:
        """保存配置并初始化命令记录与探测输出。"""
        self.settings = settings
        self.commands: list[str] = []
        self.toplevel = toplevel
        self.physical = physical
        self.dirs = dirs
        self.files = files

    def run(self, command: str, *, cwd: str | None = None, timeout: int | None = None):
        """按命令内容返回 survey 目录、文件或 git 探测结果。"""
        self.commands.append(command)
        if "AGENT_DIRS" in command:
            root = "1" if self.toplevel == self.physical else "0"
            return ExecResult(
                command=command,
                exit_code=0,
                stdout=(
                    f"AGENT_DIRS\n{self.dirs}"
                    f"AGENT_FILES\n{self.files}"
                    f"AGENT_GIT\nINSIDE=1\nHEAD=abc123\nROOT={root}\nCLEAN=1\n"
                ),
                stderr="",
                duration_ms=1,
            )
        if "rev-parse --is-inside-work-tree" in command:
            return ExecResult(
                command=command, exit_code=0, stdout="true\n", stderr="", duration_ms=1
            )
        if "rev-parse --show-toplevel" in command:
            return ExecResult(
                command=command,
                exit_code=0,
                stdout=f"{self.toplevel}\n",
                stderr="",
                duration_ms=1,
            )
        if command.strip().startswith("pwd"):
            return ExecResult(
                command=command,
                exit_code=0,
                stdout=f"{self.physical}\n",
                stderr="",
                duration_ms=1,
            )
        if "git status --porcelain" in command:
            return ExecResult(
                command=command, exit_code=0, stdout="", stderr="", duration_ms=1
            )
        if "-type f" in command:
            return ExecResult(
                command=command,
                exit_code=0,
                stdout=self.files,
                stderr="",
                duration_ms=1,
            )
        if "maxdepth 1" in command:
            return ExecResult(
                command=command,
                exit_code=0,
                stdout=self.dirs,
                stderr="",
                duration_ms=1,
            )
        return ExecResult(
            command=command,
            exit_code=0,
            stdout="HAS pytest\nDIR tests\nFILE pytest.ini\n",
            stderr="",
            duration_ms=1,
        )

    def cached_probe(self, key: str, producer):
        """直接调用 producer；该桩不缓存探测结果。"""
        return producer()

    def forget_probe(self, key: str) -> None:
        """空操作；该桩没有需要清理的缓存。"""
        return None


class _FakeKnowledgeStore:
    """记录 save 调用的知识产物存储桩。"""

    def __init__(self) -> None:
        """初始化用于记录保存调用的空列表。"""
        self.saved: list[tuple[str, str]] = []

    def save(
        self, run_id: str, kind: str, artifact_id: str, payload: Any
    ) -> str:
        """记录产物类型与 id，模拟保存成功。"""
        self.saved.append((kind, artifact_id))
        return "saved"


def test_survey_persists_arch_index_when_enabled(monkeypatch) -> None:
    """开启知识产物时，survey 生成架构简报并落库 arch 产物。"""
    import ubismart.orchestrator.survey as survey_module

    store = _FakeKnowledgeStore()
    monkeypatch.setattr(
        survey_module,
        "KnowledgeStore",
        lambda sandbox, root: store,
    )
    monkeypatch.setattr(
        survey_module,
        "collect_arch_sources",
        lambda sandbox, root, settings: (
            {
                "pkg/core.py": "def run():\n    return 1\n",
                "pkg/api.py": "from pkg.core import run\n",
            },
            {"languages": {"python": 2}, "sampled": 2},
        ),
    )
    settings = _settings(
        deep_workflows_enabled=True,
        knowledge_artifacts_enabled=True,
        arch_workflow_enabled=True,
        arch_incremental_index=False,
        orchestrator_repo_map_lazy=False,
    )
    node = make_survey_node(
        _SurveySandbox(settings), "/ws", settings  # type: ignore[arg-type]
    )
    out = node(
        {
            "repo_profile": {"file_count": 2},
            "thread_id": "t",
            "request": "修改 run",
        },
        None,
    )

    assert out["knowledge_run_id"]
    assert out["repo_summary"]["arch_brief"].startswith("[架构简报]")
    assert any(kind == "arch" for kind, _ in store.saved)


def test_survey_collects_top_dirs_and_test_command() -> None:
    """survey 汇总顶层目录/文件、测试命令与 git 元信息。"""
    sandbox = _SurveySandbox(_settings())
    node = make_survey_node(sandbox, "/ws")  # type: ignore[arg-type]
    out = node({"repo_profile": {"file_count": 50, "test_file_count": 4}}, None)

    summary = out["repo_summary"]
    assert summary["file_count"] == 50
    assert summary["top_dirs"] == ["app", "tests"]
    assert summary["top_files"] == ["main.py", "pyproject.toml"]
    assert summary["test_command"] == "python3 -m pytest -q"
    assert summary["git"] is True
    assert summary["git_root"] is True
    assert summary["git_clean"] is True
    assert summary["git_head"] == "abc123"


def test_survey_excludes_agent_state_from_the_dirty_check() -> None:
    """`.agent/` 是 agent 自己的产物；它不该让写编排在第二次运行时被关掉。"""
    sandbox = _SurveySandbox(_settings())
    node = make_survey_node(sandbox, "/ws")  # type: ignore[arg-type]

    node({"repo_profile": {"file_count": 50}}, None)

    status_commands = [
        command for command in sandbox.commands if "git status --porcelain" in command
    ]
    assert status_commands
    assert ":(exclude).agent" in status_commands[0]
    assert ":(exclude,glob)**/__pycache__/**" in status_commands[0]


def test_survey_marks_a_non_root_workspace() -> None:
    """工作区是仓库子目录时，patch 路径会错位；必须显式禁用写编排。"""
    sandbox = _SurveySandbox(_settings(), toplevel="/repo", physical="/repo/sub")
    node = make_survey_node(sandbox, "/repo/sub")  # type: ignore[arg-type]

    out = node({"repo_profile": {"file_count": 50}}, None)

    assert out["repo_summary"]["git_root"] is False


def test_compact_repo_summary_omits_repo_map_and_caps_lists() -> None:
    """精简摘要去掉庞大的 repo_map，截断列表，并把文档/图片换成计数。"""
    compact = compact_repo_summary(
        {
            "file_count": 50,
            "repo_map": "x" * 5_000,
            "top_dirs": [f"d{i}" for i in range(30)],
            "top_files": [f"f{i}.py" for i in range(30)],
            "documents": ["a.pdf", "b.docx"],
            "images": ["c.png"],
            "uploads": ["d.pdf", "e.png", "f.docx"],
        }
    )

    assert "repo_map" not in compact
    assert len(compact["top_dirs"]) == 20
    assert len(compact["top_files"]) == 20
    assert compact["document_count"] == 2
    assert compact["image_count"] == 1
    assert compact["upload_count"] == 3


def test_survey_skips_repo_map_when_lazy(monkeypatch) -> None:
    """lazy 模式下 survey 不构建 repo_map，避免冷启动做全量扫描。"""
    called: list[int] = []
    monkeypatch.setattr(
        "ubismart.orchestrator.survey.collect_python_sources",
        lambda *args: called.append(1) or [],
    )
    sandbox = _SurveySandbox(_settings())
    node = make_survey_node(
        sandbox, "/ws", _settings(orchestrator_repo_map_lazy=True)
    )  # type: ignore[arg-type]

    out = node({"repo_profile": {"file_count": 50}}, None)

    assert called == []
    assert "repo_map" not in out["repo_summary"]


def test_select_workflow_honors_force_workflow() -> None:
    """force_workflow 直接生效（不调 LLM），并清空该字段防重复触发。"""
    node = make_select_workflow_node(
        _StructuredLLM(_Structured(error=RuntimeError("should not call LLM"))),  # type: ignore[arg-type]
        _settings(orchestrator_write_enabled=True),
        allow_write=True,
    )

    out = _run(
        node(
            {
                "messages": [HumanMessage(content="修复")],
                "force_workflow": "orchestrated_implement",
                "orchestrator_fix_mode": True,
                "repo_summary": {
                    "file_count": 50,
                    "git": True,
                    "git_root": True,
                    "git_clean": False,
                },
            },
            None,
        )
    )

    assert out["workflow"] == "orchestrated_implement"
    assert out["force_workflow"] == ""


def test_plan_tasks_fix_mode_allows_implement_after_merge() -> None:
    """修复模式允许在已合并结果基础上再 plan implement，并加 fxN 前缀。"""
    graph = TaskGraph(
        tasks=[
            TaskSpec(
                id="t1",
                role="implement",
                goal="修失败项",
                write_scope=["app/x.py"],
            )
        ]
    )
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(graph)),
        _settings(orchestrator_write_enabled=True),
        allow_write=True,
    )

    out = _run(
        node(
            {
                "messages": [HumanMessage(content="修复")],
                "workflow": "orchestrated_implement",
                "orchestrator_fix_mode": True,
                "orchestrator_fix_rounds_used": 1,
                "worker_results": [
                    {"task_id": "old", "role": "implement", "merged": True}
                ],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )

    assert out["orchestrator_degraded"] is False
    assert [task["id"] for task in out["tasks"]] == ["fx1-t1"]


def test_plan_tasks_repairs_a_degraded_graph_when_enabled() -> None:
    """开启计划修复时，非法图会再请求一次模型，修复后通过。"""
    bad = TaskGraph(
        tasks=[
            TaskSpec(id="t1", role="explore", goal="定位"),
            TaskSpec(id="t1", role="explore", goal="重复 id"),
        ]
    )
    good = TaskGraph(
        tasks=[TaskSpec(id="t1", role="explore", goal="定位")]
    )
    structured = _SequenceStructured([bad, good])
    node = make_plan_tasks_node(
        _StructuredLLM(structured),  # type: ignore[arg-type]
        _settings(orchestrator_plan_repair=True),
    )

    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改功能")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )

    assert structured.calls == 2
    assert out["orchestrator_degraded"] is False
    assert [task["id"] for task in out["tasks"]] == ["t1"]
    assert "修复后通过" in out["orchestrator_summary"]


def test_plan_tasks_skips_repair_when_disabled() -> None:
    """关闭计划修复时只调用一次模型，非法图直接降级。"""
    bad = TaskGraph(
        tasks=[
            TaskSpec(id="t1", role="explore", goal="定位"),
            TaskSpec(id="t1", role="explore", goal="重复 id"),
        ]
    )
    structured = _SequenceStructured([bad])
    node = make_plan_tasks_node(
        _StructuredLLM(structured),  # type: ignore[arg-type]
        _settings(orchestrator_plan_repair=False),
    )

    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改功能")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )

    assert structured.calls == 1
    assert out["orchestrator_degraded"] is True


def test_plan_review_failure_triggers_one_repair(monkeypatch) -> None:
    """计划评审不通过时只补一次修复；修复后通过则清掉失败标记。"""
    initial = TaskGraph(
        tasks=[TaskSpec(id="t1", role="explore", goal="定位")]
    )
    repaired = TaskGraph(
        tasks=[
            TaskSpec(
                id="t1",
                role="explore",
                goal="定位",
                acceptance=["找到入口"],
            )
        ]
    )
    structured = _SequenceStructured([initial, repaired])
    reviews: list[bool] = []

    def fake_review(contract, tasks, *, request):  # noqa: ANN001
        """首次评审失败、第二次通过，用于验证只触发一次修复。"""
        reviews.append(True)
        if len(reviews) == 1:
            return PlanReview(ok=False, reasons=["缺少验收映射"])
        return PlanReview(ok=True, reasons=[])

    monkeypatch.setattr(plan_module, "review_plan", fake_review)
    node = make_plan_tasks_node(
        _StructuredLLM(structured),
        _settings(orchestrator_plan_repair=True),
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="定位入口")],
                "repo_summary": {
                    "file_count": 50,
                    "top_dirs": ["app"],
                },
            },
            None,
        )
    )

    assert structured.calls == 2
    assert len(reviews) == 2
    assert out["plan_review_failed"] is False
    assert "修复后通过" in out["orchestrator_summary"]


def test_filter_task_paths_drops_unknown_top_dirs() -> None:
    """过滤掉仓库里不存在的路径，并返回被移除清单。"""
    summary = {
        "top_dirs": ["app", "pkg", "tests", "docs", "scripts"],
        "top_files": ["README.md"],
    }
    tasks = [
        {
            "inputs": ["app/a.py", "missing/b.py", "README.md"],
            "write_scope": ["app", "ghost"],
        }
    ]

    out, removed = _filter_task_paths(tasks, summary)

    assert out[0]["inputs"] == ["app/a.py", "README.md"]
    assert out[0]["write_scope"] == ["app"]
    assert set(removed) == {"missing/b.py", "ghost"}


def test_salvage_task_graph_fixes_only_safe_noise() -> None:
    """兜底修复只处理安全噪声：去自依赖、改 implement 为 full、清只读写范围。"""
    tasks = [
        {
            "id": "t1",
            "role": "explore",
            "goal": "看",
            "depends_on": ["t1", "missing"],
        },
        {
            "id": "t2",
            "role": "implement",
            "goal": "改",
            "write_scope": ["app"],
            "depends_mode": "any",
        },
        {
            "id": "t3",
            "role": "review",
            "goal": "审",
            "write_scope": ["app"],
        },
    ]

    out = _salvage_task_graph(tasks)

    assert out[0]["depends_on"] == []
    assert out[1]["depends_mode"] == "full"
    assert out[2]["write_scope"] == []
    parsed, degraded, errors = validate_tasks(
        out, request="改", max_tasks=6, allow_write=True
    )
    assert degraded is False
    assert errors == []


def test_implement_repo_map_keeps_only_the_write_scope() -> None:
    """给 implement 的 repo_map 裁剪到 write_scope，减少无关上下文。"""
    full = "\n".join(
        [f"src/a/mod{i}.py: def f{i}" for i in range(60)]
        + [f"src/b/mod{i}.py: def f{i}" for i in range(60)]
    )
    task = {
        "role": "implement",
        "write_scope": ["src/b"],
        "inputs": [],
    }

    text = _implement_repo_map(full, task)

    assert "src/b/mod0.py" in text
    assert "src/a/mod0.py" not in text
    assert len(text) < len(full)


def test_plan_tasks_builds_repo_map_lazily_once() -> None:
    """repo_map 延迟构建且整轮只构建一次，并挂到任务上。"""
    calls: list[tuple[str, str]] = []

    def builder(request: str, knowledge_run_id: str) -> dict[str, Any]:
        """记录调用参数并返回假 repo map，用于验证只构建一次。"""
        calls.append((request, knowledge_run_id))
        return {"python_files": 2, "repo_map": "app/a.py: def a"}

    graph = TaskGraph(
        tasks=[TaskSpec(id="t1", role="explore", goal="定位实现")]
    )
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(graph)),
        _settings(),
        repo_map_builder=builder,
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改功能")],
                "repo_summary": {"file_count": 50, "top_dirs": ["app"]},
            },
            None,
        )
    )

    assert calls == [("改功能", "")]
    assert out["tasks"][0]["repo_map"] == "app/a.py: def a"


class _PatchPathSandbox:
    """固定返回给定 stdout 的沙箱桩，用于 patch 路径解析。"""

    def __init__(self, stdout: str) -> None:
        """保存固定 stdout，供补丁路径解析测试使用。"""
        self.stdout = stdout

    def run(self, command: str, *, cwd: str | None = None, timeout: int | None = None):
        """忽略命令，返回预设 stdout 的成功执行结果。"""
        return ExecResult(
            command=command,
            exit_code=0,
            stdout=self.stdout,
            stderr="",
            duration_ms=1,
        )


def test_patch_paths_parses_numstat_output() -> None:
    """从 numstat 的 NUL 分隔输出解析出补丁涉及的路径。"""
    sandbox = _PatchPathSandbox("1\t1\tapp/a.py\0")

    paths, error = _patch_paths(sandbox, "/ws/t.patch", "/ws")  # type: ignore[arg-type]

    assert error == ""
    assert paths == ["app/a.py"]


def test_patch_paths_rejects_paths_outside_the_workspace() -> None:
    """补丁路径越出工作区时拒绝合并，并给出错误。"""
    sandbox = _PatchPathSandbox("1\t1\t../outside.py\0")

    paths, error = _patch_paths(sandbox, "/ws/t.patch", "/ws")  # type: ignore[arg-type]

    assert paths == []
    assert "不允许合并" in error


def test_worktree_id_isolates_retry_attempts() -> None:
    """重试使用不同的 worktree 目录，避免上次残留影响本次；同参数稳定。"""
    from ubismart.orchestrator.implement import _safe_id, _worktree_id

    assert _worktree_id("t1", 1) == _safe_id("t1")
    assert _worktree_id("t1", 2) != _worktree_id("t1", 1)
    assert _worktree_id("t1", 2) == _worktree_id("t1", 2)


def test_safe_id_keeps_long_task_ids_distinct() -> None:
    """超长 id 截断后仍需保留区分度，尾部不同名不能被压成同一个。"""
    prefix = "task-" + "x" * 60

    assert _safe_id(f"{prefix}-a") != _safe_id(f"{prefix}-b")


def test_plan_tasks_validates_and_initializes_status() -> None:
    """合法计划会初始化每个任务的 pending 状态，且不标记降级。"""
    graph = TaskGraph(
        tasks=[
            TaskSpec(id="t1", role="explore", goal="定位实现"),
            TaskSpec(id="t2", role="test", goal="跑测试"),
        ]
    )
    node = make_plan_tasks_node(_StructuredLLM(_Structured(graph)), _settings())
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改功能")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )
    assert [t["id"] for t in out["tasks"]] == ["t1", "t2"]
    assert out["task_status"] == {"t1": "pending", "t2": "pending"}
    assert out["orchestrator_degraded"] is False


def test_plan_tasks_applies_change_contract_waves() -> None:
    """跨模块变更契约的波次被写入任务 stage，并把依赖放成 any。"""
    graph = TaskGraph(
        tasks=[
            TaskSpec(
                id="t1",
                role="implement",
                goal="先改接口",
                write_scope=["pkg/core.py"],
            ),
            TaskSpec(
                id="t2",
                role="implement",
                goal="再改调用方",
                write_scope=["pkg/api.py"],
                depends_on=["t1"],
            ),
        ]
    )
    contract = {
        "waves": [
            {"stage": 0, "files": ["pkg/core.py"], "modules": ["pkg.core"]},
            {"stage": 1, "files": ["pkg/api.py"], "modules": ["pkg.api"]},
        ]
    }
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(graph)),
        _settings(
            orchestrator_write_enabled=True,
            orchestrator_plan_repair=False,
        ),
        allow_write=True,
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改接口")],
                "workflow": "orchestrated_implement",
                "repo_summary": {
                    "file_count": 50,
                    "git": True,
                    "git_root": True,
                    "git_clean": True,
                },
                "change_contract": contract,
            },
            None,
        )
    )

    assert out["orchestrator_degraded"] is False
    assert [task["stage"] for task in out["tasks"]] == [0, 1]
    assert out["tasks"][1]["depends_mode"] == "any"
    assert out["change_contract"]["waves"]


def test_plan_tasks_attaches_knowledge_run_id() -> None:
    """知识产物 run_id 透传到每个任务，便于 worker 引用资料。"""
    graph = TaskGraph(
        tasks=[TaskSpec(id="t1", role="explore", goal="定位实现")]
    )
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(graph)),
        _settings(orchestrator_plan_repair=False),
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改功能")],
                "repo_summary": {"file_count": 50},
                "knowledge_run_id": "run-1",
            },
            None,
        )
    )

    assert out["tasks"][0]["knowledge_run_id"] == "run-1"


def test_plan_tasks_dedupes_identical_readonly_tasks() -> None:
    """内容完全相同的只读任务被去重，并记下并行宽度与收益。"""
    graph = TaskGraph(
        tasks=[
            TaskSpec(id="t1", role="explore", goal="定位入口", inputs=["a.py"]),
            TaskSpec(id="t2", role="explore", goal="定位入口", inputs=["a.py"]),
        ]
    )
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(graph)),
        _settings(orchestrator_plan_repair=False),
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改功能")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )

    assert [task["id"] for task in out["tasks"]] == ["t1"]
    assert out["orchestrator_parallel_width"] == 1
    assert out["orchestrator_parallel_gain"] == 1.0
    assert "去重" in out["orchestrator_summary"]


def test_plan_tasks_attaches_repo_map_to_each_task() -> None:
    """已有 repo_map 时直接挂到任务上，供 worker 使用。"""
    graph = TaskGraph(
        tasks=[TaskSpec(id="t1", role="explore", goal="定位实现")]
    )
    node = make_plan_tasks_node(_StructuredLLM(_Structured(graph)), _settings())
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改功能")],
                "repo_summary": {
                    "file_count": 50,
                    "repo_map": "app/main.py: def main",
                },
            },
            None,
        )
    )

    assert out["tasks"][0]["repo_map"] == "app/main.py: def main"


def test_plan_tasks_write_mode_falls_back_to_one_implement_task() -> None:
    """写模式计划失败时兜底为单条 implement 任务，写范围取顶层目录。"""
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(error=RuntimeError("boom"))),
        _settings(orchestrator_write_enabled=True),
        allow_write=True,
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="两件事一起做")],
                "workflow": "orchestrated_implement",
                "repo_summary": {
                    "file_count": 50,
                    "top_dirs": ["app", "tests"],
                },
            },
            None,
        )
    )
    assert out["orchestrator_degraded"] is True
    assert len(out["tasks"]) == 1
    assert out["tasks"][0]["role"] == "implement"
    assert out["tasks"][0]["write_scope"] == ["app"]


def test_plan_tasks_write_fallback_uses_top_level_files_in_a_flat_repo() -> None:
    """扁平仓库没有顶层目录；兜底应收敛到顶层文件，而不是让写路径消失。"""
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(error=RuntimeError("boom"))),
        _settings(orchestrator_write_enabled=True),
        allow_write=True,
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="修好 main.py")],
                "workflow": "orchestrated_implement",
                "repo_summary": {
                    "file_count": 50,
                    "top_dirs": [],
                    "top_files": ["main.py", "pyproject.toml"],
                },
            },
            None,
        )
    )

    assert out["orchestrator_degraded"] is True
    assert len(out["tasks"]) == 1
    assert out["tasks"][0]["role"] == "implement"
    assert out["tasks"][0]["write_scope"] == ["main.py", "pyproject.toml"]


def test_plan_tasks_write_fallback_reports_an_empty_workspace() -> None:
    """既没有目录也没有文件时，必须明确说明写编排降级。"""
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(error=RuntimeError("boom"))),
        _settings(orchestrator_write_enabled=True),
        allow_write=True,
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改点什么")],
                "workflow": "orchestrated_implement",
                "repo_summary": {"file_count": 50, "top_dirs": [], "top_files": []},
            },
            None,
        )
    )

    assert out["orchestrator_degraded"] is True
    assert "没有可用的顶层目录或文件" in out["orchestrator_summary"]


def test_plan_tasks_falls_back_on_structured_failure() -> None:
    """模型结构化解析失败时降级为单条 explore 任务。"""
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(error=RuntimeError("boom"))), _settings()
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改功能")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )
    assert out["orchestrator_degraded"] is True
    assert len(out["tasks"]) == 1
    assert out["tasks"][0]["role"] == "explore"


def test_plan_tasks_adds_a_second_task_when_model_returns_one() -> None:
    """开启补充后，模型只给一条任务时自动补一条 explore-tests。"""
    graph = TaskGraph(tasks=[TaskSpec(id="t1", role="explore", goal="定位")])
    node = make_plan_tasks_node(
        _StructuredLLM(_Structured(graph)),
        _settings(orchestrator_add_explore_tests=True),
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="改功能")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )
    assert len(out["tasks"]) == 2
    assert out["tasks"][1]["id"] == "explore-tests"


def test_dispatch_runs_ready_tasks_concurrently() -> None:
    """屏障要求两个 worker 同时到达，证明 dispatch 真的并发执行。"""
    barrier = asyncio.Barrier(2)
    seen: list[str] = []

    async def runner(task, **_kwargs):
        """记录已启动任务并在屏障处等待，验证并发执行。"""
        seen.append(task["id"])
        await asyncio.wait_for(barrier.wait(), timeout=1)
        return WorkerResult(
            task_id=task["id"],
            role=task["role"],
            worker_id=f"{task['role']}:{task['id']}",
            goal=task["goal"],
            status="success",
            summary="ok",
        )

    node = make_dispatch_node(
        worker_runner=runner, settings=_settings(orchestrator_max_concurrent_workers=2)
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="r")],
                "cwd": "/ws",
                "tasks": [
                    {"id": "t1", "role": "explore", "goal": "a"},
                    {"id": "t2", "role": "explore", "goal": "b"},
                ],
                "task_status": {"t1": "pending", "t2": "pending"},
                "worker_results": [],
                "orchestrator_round": 0,
            },
            None,
        )
    )

    assert sorted(seen) == ["t1", "t2"]
    assert out["task_status"] == {"t1": "success", "t2": "success"}
    assert len(out["worker_results"]) == 2
    assert out["orchestrator_round"] == 1


def test_dispatch_isolates_a_failed_worker() -> None:
    """一个 worker 抛异常只把该任务标 failed，不影响并行的其他任务。"""
    async def runner(task, **_kwargs):
        """t1 抛异常、其余成功，验证失败被隔离。"""
        if task["id"] == "t1":
            raise RuntimeError("boom")
        return WorkerResult(
            task_id=task["id"], role=task["role"], status="success", summary="ok"
        )

    node = make_dispatch_node(
        worker_runner=runner, settings=_settings(orchestrator_task_retries=0)
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="r")],
                "tasks": [
                    {"id": "t1", "role": "explore", "goal": "a"},
                    {"id": "t2", "role": "explore", "goal": "b"},
                ],
                "task_status": {"t1": "pending", "t2": "pending"},
            },
            None,
        )
    )
    assert out["task_status"]["t1"] == "failed"
    assert out["task_status"]["t2"] == "success"


def test_dispatch_retries_a_failed_task_before_blocking_dependents() -> None:
    """任务在同一节点内重试，成功后才放行依赖；记录两次尝试。"""
    calls: list[str] = []

    async def runner(task, **_kwargs):
        """首次失败、重试成功，验证重试后放行依赖。"""
        calls.append(task["id"])
        if len(calls) == 1:
            return WorkerResult(
                task_id=task["id"], role=task["role"], status="failed", summary="boom"
            )
        return WorkerResult(
            task_id=task["id"], role=task["role"], status="success", summary="ok"
        )

    node = make_dispatch_node(
        worker_runner=runner,
        settings=_settings(orchestrator_task_retries=1),
    )
    state = {
        "messages": [HumanMessage(content="r")],
        "tasks": [{"id": "t1", "role": "explore", "goal": "a"}],
        "task_status": {"t1": "pending"},
        "task_attempts": {},
        "worker_results": [],
        "orchestrator_round": 0,
    }

    # scheduler 在同一个节点内完成重试，不再需要调用方再进一轮。
    out = _run(node(state, None))
    assert out["task_status"]["t1"] == "success"
    assert out["task_attempts"] == {"t1": 2}
    assert [r["attempt"] for r in out["worker_results"]] == [1, 2]


def test_failed_task_without_retries_blocks_dependents() -> None:
    """不重试时失败任务直接阻断下游；synthesize 把下游标 blocked。"""
    async def runner(task, **_kwargs):
        """始终返回失败，验证无重试时阻塞依赖。"""
        return WorkerResult(
            task_id=task["id"], role=task["role"], status="failed", summary="boom"
        )

    node = make_dispatch_node(
        worker_runner=runner,
        settings=_settings(orchestrator_task_retries=0),
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="r")],
                "tasks": [
                    {"id": "t1", "role": "explore", "goal": "a", "depends_on": []},
                    {"id": "t2", "role": "explore", "goal": "b", "depends_on": ["t1"]},
                ],
                "task_status": {"t1": "pending", "t2": "pending"},
                "task_attempts": {},
                "worker_results": [],
                "orchestrator_round": 0,
            },
            None,
        )
    )
    assert out["task_status"]["t1"] == "failed"

    synth = asyncio.run(
        make_synthesize_node(_settings())(
            {
                "tasks": [
                    {"id": "t1", "depends_on": []},
                    {"id": "t2", "depends_on": ["t1"]},
                ],
                "task_status": out["task_status"],
                "worker_results": out["worker_results"],
            },
            None,
        )
    )
    assert synth["task_status"]["t2"] == "blocked"


def test_review_role_uses_the_review_runner() -> None:
    """role=review 的任务分派给 review_runner，并保留 findings。"""
    async def review_runner(**_kwargs):
        """返回带发现项的审查产物，验证复用审查 runner。"""
        return SubAgentArtifact(
            agent_id="review:r1",
            parent_call_id="r1",
            role="review",
            goal="审查",
            status="success",
            summary="发现一个风险",
            findings=["[warning] app/x.py 边界条件"],
        )

    runner = make_worker_runner(
        explore_runner=None,
        review_runner=review_runner,  # type: ignore[arg-type]
        sandbox=None,  # type: ignore[arg-type]
        root="/ws",
    )
    result = _run(
        runner(
            {"id": "r1", "role": "review", "goal": "审查"},
            parent_request="r",
            cwd="/ws",
        )
    )
    assert result.role == "review"
    assert result.summary == "发现一个风险"
    assert result.findings == ["[warning] app/x.py 边界条件"]


def test_readonly_worker_forwards_tool_calls() -> None:
    """explore/review 的 tool_calls 必须进入 WorkerResult。

    runtime 用 `len(result.tool_calls)` 生成 `WorkerFinished.tool_calls`。
    漏掉这一步时，只读 worker 在评测里恒为 0 次工具调用 —— 看起来像
    “worker 什么都没做”，实际只是指标没透传。
    """
    calls = [{"name": "file_read", "ok": True}]

    async def explore_runner(**_kwargs):
        """返回带工具调用的只读产物，验证工具调用被转发。"""
        return SubAgentArtifact(
            agent_id="explore:e1",
            parent_call_id="e1",
            role="explore",
            goal="定位",
            status="success",
            summary="ok",
            tool_calls=list(calls),
        )

    runner = make_worker_runner(
        explore_runner=explore_runner,  # type: ignore[arg-type]
        review_runner=None,
        sandbox=None,  # type: ignore[arg-type]
        root="/ws",
    )
    result = _run(
        runner(
            {"id": "e1", "role": "explore", "goal": "定位"},
            parent_request="r",
            cwd="/ws",
        )
    )

    assert result.tool_calls == calls


def test_escalate_uses_fallback_runner_and_forwards_citations() -> None:
    """escalate 任务改走强模型 runner，并把引用透传进结果。"""
    calls: list[str] = []

    async def primary(**_kwargs):
        """低成本 runner 返回失败，用于触发升级。"""
        calls.append("cheap")
        return SubAgentArtifact(
            agent_id="explore:e1",
            parent_call_id="e1",
            role="explore",
            goal="定位",
            status="failed",
            summary="便宜模型没做成",
        )

    async def fallback(**_kwargs):
        """强模型 runner 成功并带引用，验证引用被转发。"""
        calls.append("strong")
        return SubAgentArtifact(
            agent_id="explore:e1",
            parent_call_id="e1",
            role="explore",
            goal="定位",
            status="success",
            summary="主模型完成",
            citations=[{"path": "a.py", "line": 3, "note": "入口"}],
        )

    runner = make_worker_runner(
        explore_runner=primary,  # type: ignore[arg-type]
        explore_fallback_runner=fallback,  # type: ignore[arg-type]
        sandbox=None,  # type: ignore[arg-type]
        root="/ws",
    )
    result = _run(
        runner(
            {"id": "e1", "role": "explore", "goal": "定位", "escalate": True},
            parent_request="r",
            cwd="/ws",
        )
    )

    assert calls == ["strong"]
    assert result.summary == "主模型完成"
    assert result.citations == [{"path": "a.py", "line": 3, "note": "入口"}]


def test_worker_runner_forwards_the_session_brief() -> None:
    """会话约束摘要被注入到 worker 的参数里，而不是复制整套 messages。"""
    seen: dict[str, Any] = {}

    async def review_runner(**kwargs):
        """记录收到的参数，验证会话简报被传入 runner。"""
        seen.update(kwargs)
        return SubAgentArtifact(
            agent_id="review:r1",
            parent_call_id="r1",
            role="review",
            goal="审查",
            status="success",
            summary="ok",
        )

    runner = make_worker_runner(
        explore_runner=None,
        review_runner=review_runner,  # type: ignore[arg-type]
        sandbox=None,  # type: ignore[arg-type]
        root="/ws",
    )
    _run(
        runner(
            {"id": "r1", "role": "review", "goal": "审查"},
            parent_request="当前请求",
            session_brief="之前轮次：不要改测试",
            cwd="/ws",
        )
    )

    assert seen["args"]["session_brief"] == "之前轮次：不要改测试"


def test_synthesize_uses_latest_attempt_and_reports_file_overlap() -> None:
    """汇总采用最新尝试而非旧失败；多个 worker 关注同一文件会被报告。"""
    node = make_synthesize_node(_settings())
    results = [
        WorkerResult(
            task_id="t1",
            role="explore",
            status="failed",
            summary="first",
            files=["app/x.py"],
            attempt=1,
        ).model_dump(),
        WorkerResult(
            task_id="t1",
            role="explore",
            status="success",
            summary="second",
            files=["app/x.py"],
            attempt=2,
        ).model_dump(),
        WorkerResult(
            task_id="t2",
            role="review",
            status="success",
            summary="review",
            files=["app/x.py"],
            findings=["[blocking] x"],
            attempt=1,
        ).model_dump(),
    ]
    out = asyncio.run(
        node(
            {
                "tasks": [
                    {"id": "t1", "depends_on": []},
                    {"id": "t2", "depends_on": []},
                ],
                "task_status": {"t1": "success", "t2": "success"},
                "worker_results": results,
            },
            None,
        )
    )
    context = out["worker_context"]
    assert "第 2 次尝试" in context
    assert "first" not in context
    assert "多 worker 关注同一文件" in context
    assert "app/x.py" in context
    assert "重叠文件 1" in out["orchestrator_summary"]


class _MergeSandbox:
    """记录命令的假沙箱；ok 控制 `git apply` 类命令成功或冲突。"""

    def __init__(self, *, ok: bool = True) -> None:
        """保存合并是否成功并初始化命令记录。"""
        self.ok = ok
        self.commands: list[str] = []

    def run(self, command: str, *, cwd: str | None = None, timeout: int | None = None):
        """记录命令，按预设成功或失败返回执行结果。"""
        self.commands.append(command)
        return ExecResult(
            command=command,
            exit_code=0 if self.ok else 1,
            stdout="",
            stderr="" if self.ok else "patch conflict",
            duration_ms=1,
        )


def test_dispatch_runs_an_any_mode_review_after_a_partial_dependency() -> None:
    """依赖处于 partial 时，any 模式的 review 仍能被派发执行。"""
    called: list[str] = []

    async def runner(task, **_kwargs):
        """记录被调任务并返回成功，验证 any 模式审查被触发。"""
        called.append(task["id"])
        return WorkerResult(
            task_id=task["id"],
            role=task["role"],
            status="success",
            summary="审查完成",
        )

    node = make_dispatch_node(worker_runner=runner, settings=_settings())
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="r")],
                "tasks": [
                    {"id": "t1", "role": "implement", "goal": "改"},
                    {
                        "id": "t2",
                        "role": "review",
                        "goal": "审查",
                        "depends_on": ["t1"],
                        "depends_mode": "any",
                    },
                ],
                "task_status": {"t1": "partial", "t2": "pending"},
                "task_attempts": {},
                "worker_results": [],
                "orchestrator_round": 0,
            },
            None,
        )
    )

    assert called == ["t2"]
    assert out["task_status"]["t2"] == "success"


def test_dispatch_streams_worker_started_before_the_worker_finishes(
    monkeypatch,
) -> None:
    """Phase 4：started 必须在 worker 运行期间发出，而不是整批结束后回放。"""
    emitted: list[tuple[float, dict[str, Any]]] = []
    runner_started = 0.0
    runner_ended = 0.0

    monkeypatch.setattr(
        scheduler_runtime,
        "get_stream_writer",
        lambda: (lambda payload: emitted.append((time.perf_counter(), payload))),
    )

    async def runner(task, **_kwargs):
        """记录起止时间并短暂休眠，验证 started 事件先于完成发出。"""
        nonlocal runner_started, runner_ended
        runner_started = time.perf_counter()
        await asyncio.sleep(0.02)
        runner_ended = time.perf_counter()
        return WorkerResult(
            task_id=task["id"],
            role=task["role"],
            worker_id=f"{task['role']}:{task['id']}",
            goal=task["goal"],
            status="success",
            summary="ok",
        )

    node = make_dispatch_node(worker_runner=runner, settings=_settings())
    _run(
        node(
            {
                "messages": [HumanMessage(content="r")],
                "tasks": [{"id": "t1", "role": "explore", "goal": "a"}],
                "task_status": {"t1": "pending"},
                "task_attempts": {},
                "worker_results": [],
                "orchestrator_round": 0,
            },
            None,
        )
    )

    starts = [(at, data) for at, data in emitted if data["type"] == "worker_started"]
    finishes = [(at, data) for at, data in emitted if data["type"] == "worker_finished"]
    assert starts and finishes
    assert starts[0][1]["attempt"] == 1
    assert starts[0][0] <= runner_started
    assert runner_ended <= finishes[0][0]


def test_dispatch_merges_implement_patches_after_the_batch() -> None:
    """一批 implement 完成后按序合并 patch，标记 merged 并置 dirty。"""
    async def runner(task, **_kwargs):
        # 快照路径由真实 WSL 集成测试覆盖；这个假 sandbox 只验证合并顺序。
        """返回带补丁路径的产物，验证批次结束后统一合并。"""
        return WorkerResult(
            task_id=task["id"],
            role="implement",
            status="success",
            summary="done",
            files=[],
            patch_path="/ws/.agent/patches/t1.patch",
        )

    sandbox = _MergeSandbox()
    node = make_dispatch_node(
        worker_runner=runner,
        settings=_settings(orchestrator_task_retries=0),
        sandbox=sandbox,  # type: ignore[arg-type]
        root="/ws",
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="r")],
                "tasks": [
                    {
                        "id": "t1",
                        "role": "implement",
                        "goal": "改",
                        "write_scope": ["app/a.py"],
                    }
                ],
                "task_status": {"t1": "pending"},
                "task_attempts": {},
                "worker_results": [],
                "orchestrator_round": 0,
            },
            None,
        )
    )
    assert out["worker_results"][0]["merged"] is True
    assert out["dirty"] is True and out["run_dirty"] is True
    assert any(command.startswith("git apply --check") for command in sandbox.commands)


def test_dispatch_marks_a_conflicting_patch_failed() -> None:
    """patch 合并冲突时任务标 failed、记录 merge_error，且不置 dirty。"""
    async def runner(task, **_kwargs):
        """返回带补丁路径的产物，验证合并冲突被标记失败。"""
        return WorkerResult(
            task_id=task["id"],
            role="implement",
            status="success",
            summary="done",
            patch_path="/ws/.agent/patches/t1.patch",
        )

    sandbox = _MergeSandbox(ok=False)
    node = make_dispatch_node(
        worker_runner=runner,
        settings=_settings(orchestrator_task_retries=0),
        sandbox=sandbox,  # type: ignore[arg-type]
        root="/ws",
    )
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="r")],
                "tasks": [
                    {
                        "id": "t1",
                        "role": "implement",
                        "goal": "改",
                        "write_scope": ["app/a.py"],
                    }
                ],
                "task_status": {"t1": "pending"},
            },
            None,
        )
    )
    assert out["worker_results"][0]["merged"] is False
    assert out["worker_results"][0]["merge_error"]
    assert out["task_status"]["t1"] == "failed"
    assert not out.get("dirty")


def test_synthesize_marks_merged_implement_tasks() -> None:
    """汇总时提示已合并结果，并告诉下游不要重做。"""
    node = make_synthesize_node(_settings())
    out = asyncio.run(
        node(
            {
                "tasks": [{"id": "t1", "depends_on": []}],
                "task_status": {"t1": "success"},
                "worker_results": [
                    WorkerResult(
                        task_id="t1",
                        role="implement",
                        status="success",
                        summary="完成",
                        files=["app/a.py"],
                        patch_path="/ws/.agent/patches/t1.patch",
                        merged=True,
                    ).model_dump()
                ],
            },
            None,
        )
    )
    assert "已合并" in out["worker_context"]
    assert "不要重做" in out["worker_context"]
    assert "已合并 1" in out["orchestrator_summary"]


def test_implement_scope_helper() -> None:
    """写范围判定按目录前缀匹配，`app2` 不应被 `app` 误判为在范围内。"""
    from ubismart.orchestrator.implement import _within_scope

    assert _within_scope("app/x.py", ["app"]) is True
    assert _within_scope("app/x.py", ["app/x.py"]) is True
    assert _within_scope("tests/x.py", ["app"]) is False
    assert _within_scope("app2/x.py", ["app"]) is False


def test_peer_dependency_failure_does_not_consume_repairs() -> None:
    """失败源自同批其他模块时不算本任务缺陷，避免白耗修复预算。"""
    from ubismart.orchestrator.implement import _peer_dependency_failure

    verification = {
        "output_tail": (
            "ImportError: cannot import name 'double' from 'pkg.m2'"
        ),
        "issues": [],
    }
    assert (
        _peer_dependency_failure(
            verification, ["pkg/m1.py"], ["pkg/m1.py"]
        )
        is True
    )
    assert (
        _peer_dependency_failure(
            verification, ["pkg/m2.py"], ["pkg/m2.py"]
        )
        is False
    )


def test_synthesize_blocks_dependents_and_counts() -> None:
    """汇总时下游被标 blocked，并统计完成/失败数（blocked 计入失败）。"""
    node = make_synthesize_node(_settings())
    out = asyncio.run(
        node(
            {
                "tasks": [
                    {"id": "t1", "depends_on": []},
                    {"id": "t2", "depends_on": ["t1"]},
                ],
                "task_status": {"t1": "failed", "t2": "pending"},
                "worker_results": [
                    WorkerResult(
                        task_id="t1",
                        role="explore",
                        status="failed",
                        summary="没找到",
                    ).model_dump()
                ],
            },
            None,
        )
    )
    assert out["task_status"]["t2"] == "blocked"
    assert out["orchestrator_completed"] == 0
    assert out["orchestrator_failed"] == 2
    assert "t2" in out["worker_context"]


def test_synthesize_caps_the_worker_context() -> None:
    """worker_context 受字符上限约束，超出时截断并标注。"""
    node = make_synthesize_node(_settings(orchestrator_context_chars=500))
    results = [
        WorkerResult(
            task_id=f"t{i}", role="explore", status="success", summary="x" * 500
        ).model_dump()
        for i in range(5)
    ]
    out = asyncio.run(
        node(
            {"tasks": [], "task_status": {}, "worker_results": results},
            None,
        )
    )
    assert len(out["worker_context"]) <= 520
    assert "汇总已截断" in out["worker_context"]


def test_orchestrator_routing() -> None:
    """入口按执行模式分流；dispatch 在有可跑任务时续跑，否则去汇总。"""
    assert route_entry({"execution_mode": "orchestrated"}) == "survey"
    assert route_entry({"execution_mode": "direct"}) == "planner"
    assert route_after_select({"workflow": "parallel_readonly"}) == "plan_tasks"
    assert route_after_select({"workflow": "orchestrated_implement"}) == "plan_tasks"
    assert route_after_select({"workflow": "direct"}) == "planner"
    route = make_route_after_dispatch(_settings())
    assert (
        route(
            {
                "tasks": [{"id": "t1", "depends_on": []}],
                "task_status": {"t1": "pending"},
                "orchestrator_round": 0,
            }
        )
        == "dispatch"
    )
    assert (
        route(
            {
                "tasks": [{"id": "t1", "depends_on": []}],
                "task_status": {"t1": "success"},
                "orchestrator_round": 1,
            }
        )
        == "synthesize"
    )


def test_plan_tasks_consumes_prefetched_tasks_without_a_second_call() -> None:
    """已有预置任务时不再调用模型，直接采用并清空预置字段。"""
    structured = _Structured(error=RuntimeError("不应再调用模型"))
    node = make_plan_tasks_node(_StructuredLLM(structured), _settings())
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="做事")],
                "repo_summary": {"file_count": 50},
                "prefetched_tasks": [
                    {
                        "id": "t1",
                        "role": "explore",
                        "goal": "定位入口",
                        "depends_on": [],
                    }
                ],
                "prefetched_degraded": False,
            },
            None,
        )
    )

    assert structured.calls == 0
    assert out["tasks"][0]["id"] == "t1"
    assert out["prefetched_tasks"] == []


def test_implement_workers_cannot_delete_files() -> None:
    """删除在主 agent 路径是 L2；worker 不经过 approval_gate，必须没有这个能力。"""
    from ubismart.orchestrator.implement import IMPLEMENT_TOOL_NAMES
    from ubismart.tools.files import DELETE_TOOL_NAME

    assert DELETE_TOOL_NAME not in IMPLEMENT_TOOL_NAMES


def test_plan_tasks_blocks_when_contract_has_unknowns() -> None:
    """契约存在未知项时记录下来（供后续挡在 scheduler 之前），并保留契约。"""
    graph = TaskGraph(
        contract=TaskContract(
            goal="实现定价",
            acceptance=[AcceptanceRule(rule="测试通过", auto=True)],
            unknown=["币种未指定"],
        ),
        tasks=[
            TaskSpec(
                id="t1",
                role="explore",
                goal="定位定价逻辑",
                acceptance=["列出 file:line 证据"],
            )
        ],
    )
    node = make_plan_tasks_node(_StructuredLLM(_Structured(graph)), _settings())
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="实现定价")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )

    assert out["contract_unknowns"] == ["币种未指定"]
    assert out["plan_review_failed"] is False
    assert out["contract"]["goal"] == "实现定价"


def test_plan_tasks_marks_review_failure_for_unverifiable_steps() -> None:
    """不可验证且无验收的步骤被判计划评审失败，原因里点明「不可验证」。"""
    graph = TaskGraph(
        contract=TaskContract(
            goal="实现定价",
            acceptance=[AcceptanceRule(rule="测试通过", auto=True)],
        ),
        tasks=[
            TaskSpec(
                id="t1",
                role="explore",
                goal="看看代码",
                acceptance=[],
                verifiable=False,
            )
        ],
    )
    node = make_plan_tasks_node(_StructuredLLM(_Structured(graph)), _settings())
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="实现定价")],
                "repo_summary": {"file_count": 50},
            },
            None,
        )
    )

    assert out["plan_review_failed"] is True
    assert any("不可验证" in reason for reason in out["contract_review"]["reasons"])


def test_replan_keeps_user_patched_contract_fields() -> None:
    """steering 重规划时，用户 patch 过的契约字段不被模型改写覆盖。"""
    graph = TaskGraph(
        contract=TaskContract(
            goal="模型想改写的目标",
            acceptance=[AcceptanceRule(rule="测试通过", auto=True)],
        ),
        tasks=[
            TaskSpec(
                id="t1",
                role="explore",
                goal="定位",
                acceptance=["列出证据"],
            )
        ],
    )
    node = make_plan_tasks_node(_StructuredLLM(_Structured(graph)), _settings())
    out = _run(
        node(
            {
                "messages": [HumanMessage(content="实现定价")],
                "repo_summary": {"file_count": 50},
                "steering_replan": True,
                "contract": {
                    "goal": "用户 patch 的目标",
                    "constraints": ["只改 pricing.py"],
                    "known": {},
                    "unknown": [],
                },
            },
            None,
        )
    )

    assert out["contract"]["goal"] == "用户 patch 的目标"
    assert out["contract"]["constraints"] == ["只改 pricing.py"]
