"""CLI 环境自检的纯函数。"""

from __future__ import annotations

import pytest

from ubismart.cli.commands import setup
from ubismart.config import Settings


class _Console:
    def print(self, *_args, **_kwargs) -> None:
        return None


@pytest.fixture(autouse=True)
def _silence_console(monkeypatch):
    """`setup.console` 是依赖 cli.app 的懒代理；单测里换成静默实现。"""
    monkeypatch.setattr(setup, "console", _Console())


def test_shell_limits_report_memory_disabled() -> None:
    """默认不限制内存不报错，但必须在自检里可见。"""
    settings = Settings(_env_file=None, shell_memory_mb=0)

    assert setup._check_shell_limits(settings) == [True]


def test_shell_limits_report_configured_memory() -> None:
    settings = Settings(_env_file=None, shell_memory_mb=2048)

    assert setup._check_shell_limits(settings) == [True]


def test_cost_estimation_without_provider_config() -> None:
    settings = Settings(_env_file=None, llm_providers="")

    assert setup._check_cost_estimation(settings) == [True]


def test_cost_estimation_with_zero_prices() -> None:
    settings = Settings(
        _env_file=None,
        llm_providers='[{"name":"p","api_key":"k","input_cost_per_1m":0}]',
    )

    assert setup._check_cost_estimation(settings) == [True]


def test_cost_estimation_with_priced_provider() -> None:
    settings = Settings(
        _env_file=None,
        llm_providers='[{"name":"p","api_key":"k","input_cost_per_1m":0.14}]',
    )

    assert setup._check_cost_estimation(settings) == [True]


def test_cost_estimation_rejects_invalid_json() -> None:
    settings = Settings(_env_file=None, llm_providers="{")

    assert setup._check_cost_estimation(settings) == [False]
