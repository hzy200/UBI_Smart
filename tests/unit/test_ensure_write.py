"""计划级零写入护栏的回归测试。"""

from __future__ import annotations

from ubismart.graph.nodes.ensure_write import ENSURE_WRITE_STEP, ensure_write
from ubismart.graph.plan import EXPLORE, IMPLEMENT, UNKNOWN, VERIFY
from ubismart.graph.routing import (
    ENSURE_WRITE,
    RESPOND,
    make_route_after_steering_final,
)


def _state(**extra) -> dict:
    base = {
        "plan": ["实现折扣"],
        "plan_kinds": [IMPLEMENT],
        "file_dirty": False,
        "write_expected": False,
        "write_gate_nudged": False,
    }
    base.update(extra)
    return base


def test_route_requires_write_when_implement_step_made_no_file_change() -> None:
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state()) == ENSURE_WRITE


def test_route_skips_when_file_dirty() -> None:
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(file_dirty=True)) == RESPOND


def test_route_skips_after_one_plan_level_nudge() -> None:
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(write_gate_nudged=True)) == RESPOND


def test_route_skips_in_read_only_mode() -> None:
    route = make_route_after_steering_final(allow_write=False)
    assert route(_state()) == RESPOND


def test_route_skips_without_implement_kind() -> None:
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(plan_kinds=[EXPLORE])) == RESPOND


def test_route_uses_write_expected_after_replan_dropped_implement() -> None:
    """replan 删掉 implement 步后，整轮仍需要写代码 —— 护栏不能因此跳过。"""
    route = make_route_after_steering_final(allow_write=True)
    assert (
        route(_state(plan_kinds=[EXPLORE], write_expected=True))
        == ENSURE_WRITE
    )


def test_route_skips_when_budget_exhausted() -> None:
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(budget_exhausted=True)) == RESPOND


def test_route_skips_when_cancelled() -> None:
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(steering_cancelled=True)) == RESPOND


def test_route_skips_when_contract_needs_clarification() -> None:
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(contract_unknowns=["库存口径"])) == RESPOND


def test_route_falls_back_to_run_dirty_for_old_checkpoint() -> None:
    route = make_route_after_steering_final(allow_write=True)
    assert route({"plan": ["实现"], "plan_kinds": [IMPLEMENT], "run_dirty": True}) == RESPOND


def test_route_skips_empty_plan() -> None:
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(plan=[])) == RESPOND


def test_ensure_write_appends_one_implement_step_and_clears_stale_evidence() -> None:
    state = {
        "plan": ["实现折扣", "跑测试"],
        "plan_kinds": [IMPLEMENT, VERIFY],
        "step_idx": 2,
        "dirty": False,
        "verification": {"status": "ok"},
        "review": {"status": "ok"},
        "last_verification": True,
        "tool_rounds": 3,
        "permission_denials": 1,
        "retry": 1,
    }
    out = ensure_write(state)

    assert out["plan"][-1] == ENSURE_WRITE_STEP
    assert out["plan_kinds"] == [IMPLEMENT, VERIFY, IMPLEMENT]
    assert out["step_idx"] == 2
    assert out["dirty"] is False
    assert out["write_expected"] is True
    assert out["write_gate_nudged"] is True
    assert out["empty_step_nudged"] is True
    assert out["tool_rounds"] == 0
    assert out["permission_denials"] == 0
    assert out["retry"] == 0
    # 之前步骤的验证/审查不能为这次新增实现背书。
    assert out["verification"] is None
    assert out["review"] is None
    assert out["last_verification"] is False


def test_ensure_write_aligns_missing_kinds_with_unknown() -> None:
    out = ensure_write({"plan": ["旧计划"], "plan_kinds": []})
    assert out["plan_kinds"] == [UNKNOWN, IMPLEMENT]
    assert out["plan"][-1] == ENSURE_WRITE_STEP
