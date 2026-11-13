"""宽度先验的历史校准与入口阈值覆盖。"""

from __future__ import annotations

from ubismart.agents.policy import RepoProfile, should_orchestrate
from ubismart.agents.width_prior import (
    WidthPrior,
    bucket_for_files,
    calibrate_bucket,
    load_prior,
    save_prior,
)
from ubismart.config import Settings


def _settings(**overrides) -> Settings:  # noqa: ANN003
    values = {
        "orchestrator_enabled": True,
        "orchestrator_min_files": 30,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_file_count_buckets() -> None:
    assert bucket_for_files(0) == "<30"
    assert bucket_for_files(29) == "<30"
    assert bucket_for_files(30) == "30-99"
    assert bucket_for_files(100) == "100-299"
    assert bucket_for_files(300) == "300+"


def test_calibration_needs_enough_samples() -> None:
    pairs = [
        {
            "direct_wall_ms": 1000,
            "orch_wall_ms": 500,
            "direct_ok": True,
            "orch_ok": True,
        }
        for _ in range(5)
    ]
    assert calibrate_bucket(pairs, min_samples=20) is None


def test_calibration_detects_a_clear_benefit() -> None:
    pairs = [
        {
            "direct_wall_ms": 1000,
            "orch_wall_ms": 600,
            "direct_tokens": 1000,
            "orch_tokens": 800,
            "direct_ok": True,
            "orch_ok": True,
        }
        for _ in range(20)
    ]
    result = calibrate_bucket(pairs, min_samples=20)
    assert result is not None
    assert result["threshold"] == 2
    assert result["wall_ratio"] == 0.6


def test_calibration_detects_harm() -> None:
    pairs = [
        {
            "direct_wall_ms": 1000,
            "orch_wall_ms": 1600,
            "direct_ok": True,
            "orch_ok": True,
        }
        for _ in range(20)
    ]
    result = calibrate_bucket(pairs, min_samples=20)
    assert result is not None
    assert result["threshold"] == 3


def test_calibration_rejects_noise() -> None:
    pairs = [
        {
            "direct_wall_ms": 1000,
            "orch_wall_ms": 600 if index % 2 == 0 else 1400,
            "direct_ok": True,
            "orch_ok": True,
        }
        for index in range(20)
    ]
    assert calibrate_bucket(pairs, min_samples=20) is None


def test_prior_round_trip(tmp_path) -> None:
    prior = WidthPrior(
        thresholds={"30-99": 3, "300+": 2},
        samples={"30-99": 40, "300+": 12},
    )
    path = tmp_path / "width_prior.json"
    assert save_prior(path, prior) is True
    loaded = load_prior(path)
    assert loaded is not None
    assert loaded.thresholds == prior.thresholds
    assert loaded.samples == prior.samples
    assert loaded.threshold(50) == 3
    assert loaded.threshold(500) == 2


def test_should_orchestrate_uses_the_calibrated_threshold() -> None:
    profile = RepoProfile(file_count=50)
    settings = _settings()
    two_files = "同时修改 app/a.py 和 app/b.py"
    three_files = "同时修改 app/a.py、app/b.py 和 pkg/c.py"

    # 规则默认阈值 2。
    assert should_orchestrate(two_files, profile, settings) is True
    # 校准后 30-99 桶要求宽度 3。
    prior = WidthPrior(thresholds={"30-99": 3})
    assert (
        should_orchestrate(two_files, profile, settings, prior=prior)
        is False
    )
    assert (
        should_orchestrate(three_files, profile, settings, prior=prior)
        is True
    )
