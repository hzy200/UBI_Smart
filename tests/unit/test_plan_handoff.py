"""handoff 快捷映射的回归测试。

只读编排（parallel_readonly）的 worker 只收集事实；主 agent 仍要实现。
此前 shortcut 会把 handoff 直接映射成纯 explore/review 计划，而 nudge 只对
implement 步生效，于是「诊断完」被当成「做完了」。允许写时必须回退到 LLM planner。
"""

from __future__ import annotations

from ubismart.graph.nodes.planner import plan_from_handoff
from ubismart.graph.plan import EXPLORE, IMPLEMENT


def _state(*tasks: dict, workflow: str = "parallel_readonly") -> dict:
    """把若干任务包装成指定工作流的协调交接状态。"""
    return {
        "workflow": workflow,
        "orchestration_handoff": {"tasks": list(tasks)},
    }


def _task(
    task_id: str,
    role: str,
    status: str,
    *,
    merged: bool = False,
) -> dict:
    """构造协调任务字典，默认标记为未合并。"""
    return {
        "task_id": task_id,
        "role": role,
        "status": status,
        "goal": f"{role} {task_id}",
        "merged": merged,
    }


def test_parallel_readonly_without_implement_falls_back_when_write_allowed() -> None:
    """允许写且无 implement 时回退到 LLM planner（返回 None）。"""
    state = _state(
        _task("t1", "explore", "partial"),
        _task("t2", "review", "partial"),
        _task("t3", "test", "success"),
    )
    assert plan_from_handoff(state, max_steps=8, allow_write=True) is None


def test_parallel_readonly_without_implement_still_maps_when_read_only() -> None:
    """只读时仍可映射为纯 explore 计划。"""
    state = _state(
        _task("t1", "explore", "partial"),
        _task("t2", "review", "partial"),
        _task("t3", "test", "success"),
    )
    mapped = plan_from_handoff(state, max_steps=8, allow_write=False)
    assert mapped is not None
    _, kinds = mapped
    assert kinds == [EXPLORE, EXPLORE]
    assert IMPLEMENT not in kinds


def test_parallel_readonly_with_implement_keeps_shortcut() -> None:
    """存在 implement 时保留快捷映射。"""
    state = _state(
        _task("t1", "explore", "partial"),
        _task("t2", "implement", "failed"),
    )
    mapped = plan_from_handoff(state, max_steps=8, allow_write=True)
    assert mapped is not None
    _, kinds = mapped
    assert IMPLEMENT in kinds


def test_parallel_readonly_with_merged_implement_keeps_shortcut() -> None:
    """已合并的 implement 不占步骤但仍走快捷映射。"""
    state = _state(
        _task("t1", "explore", "partial"),
        _task("t2", "implement", "success", merged=True),
    )
    mapped = plan_from_handoff(state, max_steps=8, allow_write=True)
    assert mapped is not None
    _, kinds = mapped
    # 已合并的 implement 不再占一步；这里只是确认不因为「没有待实现步骤」回退。
    assert kinds == [EXPLORE]


def test_document_pipeline_without_implement_keeps_shortcut() -> None:
    """文档流水线无 implement 仍保留快捷映射。"""
    state = _state(
        _task("t1", "document", "partial"),
        workflow="document_pipeline",
    )
    mapped = plan_from_handoff(state, max_steps=8, allow_write=True)
    assert mapped is not None
    _, kinds = mapped
    assert kinds == [EXPLORE]


def test_unknown_role_falls_back() -> None:
    """未知角色回退到 LLM planner。"""
    state = _state(_task("t1", "unknown_role", "success"))
    assert plan_from_handoff(state, max_steps=8, allow_write=True) is None
