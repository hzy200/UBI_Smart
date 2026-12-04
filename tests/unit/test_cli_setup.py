"""CLI 环境自检的纯函数。"""

from __future__ import annotations

import pytest

from ubismart.cli.commands import setup
from ubismart.config import Settings


class _Console:
    """消费掉所有打印输出的静默控制台替身。"""

    def print(self, *_args, **_kwargs) -> None:
        """静默吞掉所有打印输出。"""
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
    """配置了内存上限时，自检项同样应报告为通过（存在即有效）。"""
    settings = Settings(_env_file=None, shell_memory_mb=2048)

    assert setup._check_shell_limits(settings) == [True]


def test_cost_estimation_without_provider_config() -> None:
    """没有配置 provider 时按空列表处理，成本估算检查不应失败。"""
    settings = Settings(_env_file=None, llm_providers="")

    assert setup._check_cost_estimation(settings) == [True]


def test_cost_estimation_with_zero_prices() -> None:
    """单价为 0 属于合法配置（例如本地模型），不能被判为无效。"""
    settings = Settings(
        _env_file=None,
        llm_providers='[{"name":"p","api_key":"k","input_cost_per_1m":0}]',
    )

    assert setup._check_cost_estimation(settings) == [True]


def test_cost_estimation_with_priced_provider() -> None:
    """配置了正数单价时，成本估算能力检查应通过。"""
    settings = Settings(
        _env_file=None,
        llm_providers='[{"name":"p","api_key":"k","input_cost_per_1m":0.14}]',
    )

    assert setup._check_cost_estimation(settings) == [True]


def test_cost_estimation_rejects_invalid_json() -> None:
    """provider 配置不是合法 JSON 时，检查结果返回失败（False）。"""
    settings = Settings(_env_file=None, llm_providers="{")

    assert setup._check_cost_estimation(settings) == [False]
