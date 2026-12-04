"""CLI 的 --scenario / --workflow 覆盖（RFC-0013 P1）。

只测纯 helper：不启动 runtime、不碰沙箱。
"""

from __future__ import annotations

import pytest

from ubismart.cli.commands.run import _apply_scenario_overrides
from ubismart.config import Settings


def _settings() -> Settings:
    """构造仅读环境变量的最小配置。"""
    return Settings(_env_file=None)


def test_scenario_override_is_applied() -> None:
    """指定场景时落地场景档，并默认 workflow=auto。"""
    settings = _apply_scenario_overrides(_settings(), "enterprise", "")

    assert settings.scenario_profile == "enterprise"
    assert settings.workflow_override == "auto"


def test_workflow_override_is_applied() -> None:
    """指定 workflow 时覆盖 workflow_override。"""
    settings = _apply_scenario_overrides(_settings(), "", "direct")

    assert settings.workflow_override == "direct"


def test_auto_scenario_explicitly_resets_config() -> None:
    """显式 auto 会把已有场景档重置为 auto。"""
    base = Settings(_env_file=None, scenario_profile="research")

    settings = _apply_scenario_overrides(base, "auto", "")

    assert settings.scenario_profile == "auto"


def test_unknown_scenario_is_rejected() -> None:
    """未知场景名报错。"""
    with pytest.raises(ValueError, match="未知场景"):
        _apply_scenario_overrides(_settings(), "enterprisy", "")


def test_unknown_workflow_is_rejected() -> None:
    """未知 workflow 覆盖报错。"""
    with pytest.raises(ValueError, match="未知工作流覆盖"):
        _apply_scenario_overrides(_settings(), "", "parallel")
