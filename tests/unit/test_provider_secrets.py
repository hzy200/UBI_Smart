"""GUI/密钥环是显式动作，优先于 .env 的默认 provider key。

验证 _provider_specs 的 key 来源优先级：显式 secret store 覆盖 .env；
指定单个 provider 时不要求其他 provider 也有 key；store 为空时回退 .env。"""

from __future__ import annotations

from ubismart.config import Settings
from ubismart.llm.deepseek import _provider_specs


class FakeStore:
    """假密钥环：按名字返回预置值，缺失时返回空串。"""

    def __init__(self, values: dict[str, str]) -> None:
        """保存名字到密钥的映射。"""
        self.values = values

    def get(self, name: str) -> str:
        """按名字返回密钥，缺失时返回空串。"""
        return self.values.get(name, "")


def test_secret_store_overrides_default_env_key() -> None:
    """密钥环里有值时，覆盖 .env 的默认 key。"""
    settings = Settings(
        _env_file=None,
        deepseek_api_key="sk-env",
        deepseek_model="deepseek-chat",
    )
    specs = _provider_specs(settings, FakeStore({"deepseek": "sk-store"}))
    assert specs[0]["api_key"] == "sk-store"


def test_selected_provider_does_not_require_other_provider_keys() -> None:
    """显式选中 provider a 时只返回 a，另一个缺 key 的 provider 不参与。"""
    settings = Settings(
        _env_file=None,
        llm_providers=(
            '[{"name":"a","api_key":"sk-a","model":"m-a"},'
            '{"name":"b","model":"m-b"}]'
        ),
    )
    specs = _provider_specs(settings, FakeStore({}), "a")
    assert [spec["name"] for spec in specs] == ["a"]


def test_env_key_is_used_when_store_is_empty() -> None:
    """密钥环为空时回退使用 .env 的 key。"""
    settings = Settings(
        _env_file=None,
        deepseek_api_key="sk-env",
        deepseek_model="deepseek-chat",
    )
    specs = _provider_specs(settings, FakeStore({}))
    assert specs[0]["api_key"] == "sk-env"
