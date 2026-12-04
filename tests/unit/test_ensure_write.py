"""计划级零写入护栏的回归测试：该写却零写入时补一次有界实现。"""

from __future__ import annotations

from ubismart.graph.nodes.ensure_write import ENSURE_WRITE_STEP, ensure_write
from ubismart.graph.plan import EXPLORE, IMPLEMENT, UNKNOWN, VERIFY
from ubismart.graph.routing import (
    ENSURE_WRITE,
    RESPOND,
    make_route_after_steering_final,
)


def _state(**extra) -> dict:
    """构造「有 implement 步、尚未写过代码」的基线状态，按需覆盖字段。"""
    base = {
        "plan": ["实现折扣"],
        "plan_kinds": [IMPLEMENT],
        "file_dirty": False,
        "code_dirty": False,
        "write_expected": False,
        "write_gate_nudged": False,
    }
    base.update(extra)
    return base


def test_route_requires_write_when_implement_step_made_no_file_change() -> None:
    """计划里有 implement 但一个文件都没改时，路由到 ENSURE_WRITE 补实现。"""
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state()) == ENSURE_WRITE


def test_route_skips_when_code_dirty() -> None:
    """源码已改过则护栏放行，直接去答复。"""
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(code_dirty=True)) == RESPOND


def test_route_allows_when_only_non_code_files_changed() -> None:
    """写了一份审计报告也只会置 file_dirty；没有源码改动仍要补实现。"""
    route = make_route_after_steering_final(allow_write=True)
    assert (
        route(_state(file_dirty=True, code_dirty=False))
        == ENSURE_WRITE
    )


def test_route_skips_after_one_plan_level_nudge() -> None:
    """已经补过一次仍零写入时不再重复补，避免死循环。"""
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(write_gate_nudged=True)) == RESPOND


def test_route_skips_in_read_only_mode() -> None:
    """只读模式下不能要求补写，护栏整体失效。"""
    route = make_route_after_steering_final(allow_write=False)
    assert route(_state()) == RESPOND


def test_route_skips_without_implement_kind() -> None:
    """纯探索计划没有实现步骤，护栏不介入。"""
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(plan_kinds=[EXPLORE])) == RESPOND


def test_route_uses_write_expected_after_replan_dropped_implement() -> None:
    """replan 删掉 implement 步后，整轮仍需要写代码 —— 护栏不能因此跳过。"""
    route = make_route_after_steering_final(allow_write=True)
    assert (
        route(_state(plan_kinds=[EXPLORE], write_expected=True))
        == ENSURE_WRITE
    )


def test_route_allows_one_ensure_write_after_tool_budget_exhausted() -> None:
    """探索把 per-step 工具轮次吃光、尚未落笔时，仍给一次有界实现机会。"""
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(budget_exhausted=True)) == ENSURE_WRITE


def test_route_skips_exhausted_budget_without_write_expected() -> None:
    """预算耗尽且本轮本就不需要写代码时，直接答复。"""
    route = make_route_after_steering_final(allow_write=True)
    assert (
        route(
            _state(
                plan_kinds=[EXPLORE],
                write_expected=False,
                budget_exhausted=True,
            )
        )
        == RESPOND
    )


def test_route_skips_when_cancelled() -> None:
    """用户已取消时不再补写，直接收尾。"""
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(steering_cancelled=True)) == RESPOND


def test_route_skips_when_contract_needs_clarification() -> None:
    """契约仍有未知项、需要澄清时先别写，转去答复。"""
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(contract_unknowns=["库存口径"])) == RESPOND


def test_route_falls_back_to_run_dirty_for_old_checkpoint() -> None:
    """旧 checkpoint 没有 code_dirty 字段时，退回用 run_dirty 判断是否写过。"""
    route = make_route_after_steering_final(allow_write=True)
    assert route({"plan": ["实现"], "plan_kinds": [IMPLEMENT], "run_dirty": True}) == RESPOND


def test_route_skips_empty_plan() -> None:
    """空计划没有可执行步骤，直接答复。"""
    route = make_route_after_steering_final(allow_write=True)
    assert route(_state(plan=[])) == RESPOND


def test_ensure_write_appends_one_implement_step_and_clears_stale_evidence() -> None:
    """补一个 implement 步，重置预算/计数，并清掉旧步骤的验证与审查结论。"""
    state = {
        "plan": ["实现折扣", "跑测试"],
        "plan_kinds": [IMPLEMENT, VERIFY],
        "step_idx": 2,
        "dirty": False,
        "budget_exhausted": True,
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
    assert out["budget_exhausted"] is False
    assert out["require_code_write"] is True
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
    """plan_kinds 缺失时先补 UNKNOWN 对齐长度，再追加 implement。"""
    out = ensure_write({"plan": ["旧计划"], "plan_kinds": []})
    assert out["plan_kinds"] == [UNKNOWN, IMPLEMENT]
    assert out["plan"][-1] == ENSURE_WRITE_STEP
