"""provider 账单 API 对账。"""

from __future__ import annotations

import json

from ubismart.config import Settings
from ubismart.llm import billing


class _Response:
    """提供 read 与 with 协议的最小 HTTP 响应桩。"""
    def __init__(self, payload: dict) -> None:
        """把 payload 序列化为响应字节。"""
        self._payload = json.dumps(payload).encode("utf-8")

    def __enter__(self) -> _Response:
        """返回自身以支持 with 语句。"""
        return self

    def __exit__(self, *exc_info) -> None:
        """不吞异常。"""
        return None

    def read(self) -> bytes:
        """返回预序列化的响应体。"""
        return self._payload


def _settings(billing_spec: dict, *, enabled: bool = True) -> Settings:
    """构造带单个 provider 与账单配置的 Settings。"""
    return Settings(
        _env_file=None,
        billing_enabled=enabled,
        llm_providers=json.dumps(
            [
                {
                    "name": "primary",
                    "api_key": "llm-key",
                    "model": "m1",
                    "billing": billing_spec,
                }
            ]
        ),
    )


def test_openai_costs_are_summed(monkeypatch) -> None:
    """OpenAI costs 接口的多条金额被求和，并带上时间窗与鉴权。"""
    seen: list[str] = []

    def fake_urlopen(request, timeout=0):
        """记录请求 URL、校验鉴权头并返回金额列表。"""
        seen.append(request.full_url)
        assert request.headers["Authorization"] == "Bearer billing-key"
        return _Response(
            {
                "data": [
                    {
                        "results": [
                            {"amount": {"value": "0.12", "currency": "usd"}},
                            {"amount": {"value": 0.03, "currency": "usd"}},
                        ]
                    }
                ]
            }
        )

    monkeypatch.setattr(billing, "urlopen", fake_urlopen)
    settings = _settings(
        {
            "kind": "openai_costs",
            "base_url": "https://billing.invalid/v1",
            "api_key": "billing-key",
        }
    )

    results = billing.fetch_billing(settings, 100, 200)

    assert results[0].provider == "primary"
    assert results[0].cost_usd == 0.15
    assert "start_time=100" in seen[0]
    assert "end_time=200" in seen[0]


def test_generic_json_cost_and_tokens(monkeypatch) -> None:
    """通用 JSON 账单按路径取出成本与 token 数。"""
    def fake_urlopen(request, timeout=0):
        """返回含 cost 与 usage 的通用 JSON。"""
        return _Response(
            {
                "data": {
                    "cost": 1.25,
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                }
            }
        )

    monkeypatch.setattr(billing, "urlopen", fake_urlopen)
    settings = _settings(
        {
            "kind": "json",
            "url": "https://billing.invalid/usage",
            "api_key_env": "MISSING_KEY",
            "cost_path": "data.cost",
            "token_path": "data.usage",
        }
    )

    results = billing.fetch_billing(settings, 100, 200)

    assert results[0].cost_usd == 1.25
    assert results[0].input_tokens == 100
    assert results[0].output_tokens == 20


def test_billing_is_disabled_by_default(monkeypatch) -> None:
    """关闭账单时不发起任何请求。"""
    def fake_urlopen(request, timeout=0):
        """若被调用即失败，证明未发出请求。"""
        raise AssertionError("不应发起请求")

    monkeypatch.setattr(billing, "urlopen", fake_urlopen)
    settings = _settings(
        {"kind": "json", "url": "https://billing.invalid"}, enabled=False
    )

    assert billing.fetch_billing(settings, 100, 200) == []


def test_single_provider_failure_does_not_raise(monkeypatch) -> None:
    """单个 provider 网络失败写入 error，不向上抛异常。"""
    def fake_urlopen(request, timeout=0):
        """抛 OSError 模拟网络故障。"""
        raise OSError("network down")

    monkeypatch.setattr(billing, "urlopen", fake_urlopen)
    settings = _settings(
        {"kind": "json", "url": "https://billing.invalid/usage"}
    )

    results = billing.fetch_billing(settings, 100, 200)

    assert results[0].error
    assert "network down" in results[0].error
