"""judge 阈值校准与可配置 pass score。"""

from __future__ import annotations

from ubismart.knowledge.judge import deterministic_judgement
from ubismart.knowledge.judge_calibration import calibrate_threshold


def test_calibration_finds_a_separating_threshold() -> None:
    """存在可完全分开的样本时，阈值落在两类之间且精度/F1 均为 1。"""
    samples = [
        {"score": 95, "label": "pass"},
        {"score": 88, "label": "pass"},
        {"score": 40, "label": "fail"},
        {"score": 12, "label": "fail"},
    ]

    result = calibrate_threshold(samples)

    assert 41 <= result["threshold"] <= 88
    assert result["accuracy"] == 1.0
    assert result["f1"] == 1.0


def test_calibration_without_samples_uses_default() -> None:
    """无样本时退回调用方给的默认阈值，样本计数为 0。"""
    result = calibrate_threshold([], default=55)

    assert result["threshold"] == 55
    assert result["samples"] == 0


def test_calibration_skips_bad_rows() -> None:
    """非法行（score 非数值、label 未知、非 dict）被跳过并计入 skipped。"""
    result = calibrate_threshold(
        [
            {"score": 90, "label": "pass"},
            {"score": "bad", "label": "pass"},
            {"score": 10, "label": "unknown"},
            "not-a-dict",
        ]
    )

    assert result["samples"] == 1
    assert result["skipped"] == 3


def test_pass_score_can_be_configured() -> None:
    """pass_score 可配置：score 固定为 60 时，把阈值抬到 80 应判不支持。"""
    # 有 anchor、无 quote：score=60；把阈值抬到 80 应判不支持。
    sources = [{"path": "a.pdf", "anchor": "page=1"}]
    result = deterministic_judgement(
        "结论 a.pdf#page=1", sources, pass_score=80
    )

    assert result["score"] == 60
    assert result["supported"] is False
    assert result["pass_score"] == 80
