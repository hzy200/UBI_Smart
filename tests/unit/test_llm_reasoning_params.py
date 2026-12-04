"""推理参数透传：空配置不改变请求，配置后进入 ChatOpenAI 参数。"""

from __future__ import annotations

from types import SimpleNamespace

from ubismart.llm.deepseek import _reasoning_kwargs


def _settings(**overrides) -> SimpleNamespace:
    """构造仅含推理配置字段的 settings 替身。"""
    values = {
        "reasoning_effort": "",
        "reasoning_max_tokens": 0,
        "llm_extra_body": "",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_empty_reasoning_settings_change_nothing() -> None:
    """默认配置返回空 kwargs，既有请求完全不变。"""
    assert _reasoning_kwargs(_settings()) == {}


def test_reasoning_effort_is_passed_through() -> None:
    """配置 effort 后作为顶层参数透传。"""
    assert _reasoning_kwargs(_settings(reasoning_effort="high")) == {
        "reasoning_effort": "high"
    }


def test_reasoning_max_tokens_goes_to_extra_body() -> None:
    """最大推理 token 放进 extra_body，键名 provider 可识别。"""
    assert _reasoning_kwargs(_settings(reasoning_max_tokens=1024)) == {
        "extra_body": {"max_reasoning_tokens": 1024}
    }


def test_extra_body_json_is_merged() -> None:
    """额外 JSON 与最大 token 合并；同名键以 JSON 为准。"""
    kwargs = _reasoning_kwargs(
        _settings(
            reasoning_max_tokens=512,
            llm_extra_body='{"max_reasoning_tokens": 2048, "thinking": {"type": "enabled"}}',
        )
    )

    assert kwargs["extra_body"] == {
        "max_reasoning_tokens": 2048,
        "thinking": {"type": "enabled"},
    }


def test_invalid_extra_body_json_is_ignored() -> None:
    """非法 JSON 不拖垮 LLM 构造。"""
    assert (
        _reasoning_kwargs(
            _settings(
                reasoning_effort="low",
                llm_extra_body="{not json",
            )
        )
        == {"reasoning_effort": "low"}
    )
