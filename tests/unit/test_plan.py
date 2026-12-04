"""计划 kind 的对齐与兼容。

`plan` 是文本列表、`plan_kinds` 是并行列表；两者一旦错位，路由就会用错类型
（例如把 explore 当成 implement，或反过来）。这里钉住补位、截断、归一化与
旧格式（纯字符串）的兼容。
"""

from __future__ import annotations

from ubismart.graph.plan import (
    IMPLEMENT,
    UNKNOWN,
    PlanStepModel,
    align_kinds,
    current_step_kind,
)


def test_align_kinds_pads_missing_values_with_unknown() -> None:
    """kinds 短于 plan 时，缺失位补 UNKNOWN 而不是猜类型。"""
    assert align_kinds(["甲", "乙", "丙"], ["explore"]) == [
        "explore",
        UNKNOWN,
        UNKNOWN,
    ]


def test_align_kinds_truncates_extra_values() -> None:
    """kinds 多于 plan 时截断，保持两者等长。"""
    assert align_kinds(["甲"], ["explore", "implement"]) == ["explore"]


def test_align_kinds_normalizes_invalid_values() -> None:
    """大小写被归一化，无法识别的值回落 UNKNOWN。"""
    assert align_kinds(["甲"], ["Implement", "nonsense"]) == [IMPLEMENT]


def test_current_step_kind_falls_back_to_unknown() -> None:
    """缺 kinds、越界或空状态都必须安全返回 UNKNOWN。"""
    assert current_step_kind({"plan": ["甲", "乙"], "step_idx": 1}) == UNKNOWN
    assert current_step_kind({"plan": ["甲"], "step_idx": 9}) == UNKNOWN
    assert current_step_kind({}) == UNKNOWN


def test_plan_step_model_coerces_legacy_strings() -> None:
    """旧格式的纯字符串步骤被兼容为 text + UNKNOWN。"""
    step = PlanStepModel.model_validate("读一下测试")
    assert step.text == "读一下测试"
    assert step.kind == UNKNOWN


def test_plan_step_model_normalizes_kind_case() -> None:
    """kind 大小写不敏感，最终归一为规范常量。"""
    step = PlanStepModel.model_validate({"text": "改文件", "kind": "IMPLEMENT"})
    assert step.kind == IMPLEMENT
