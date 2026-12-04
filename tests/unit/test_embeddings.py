"""向量 provider 与配置构造：哈希向量、远程 OpenAI 兼容接口与安全开关。"""

from __future__ import annotations

import pytest

from ubismart.config import Settings
from ubismart.memory import embeddings as embedding_module
from ubismart.memory.embeddings import (
    EmbeddingError,
    HashEmbedder,
    RemoteOpenAIEmbeddingProvider,
    build_embedder,
    embedding_status,
)


def _settings(**overrides) -> Settings:
    """构造关闭 env 文件读取的 Settings，可由 overrides 覆盖字段。"""
    return Settings(_env_file=None, **overrides)


def test_hash_embedder_is_deterministic_and_normalized() -> None:
    """哈希向量对同一输入可重复，维度固定且已归一化（单位长度）。"""
    embedder = HashEmbedder(64)
    first = embedder.embed(["这个仓库用 pytest", "依赖用 uv"])
    second = embedder.embed(["这个仓库用 pytest", "依赖用 uv"])

    assert first == second
    assert len(first) == 2
    assert all(len(vector) == 64 for vector in first)
    assert all(
        abs(sum(value * value for value in vector) - 1.0) < 1e-6
        for vector in first
    )


def test_vector_disabled_by_default() -> None:
    """默认不启用向量，构建返回 None 且状态显示「未启用」。"""
    provider, error = build_embedder(_settings())

    assert provider is None
    assert error == ""
    assert embedding_status(_settings()) == (True, "未启用")


def test_hash_provider_can_be_enabled_explicitly() -> None:
    """显式开启 hash provider 后得到对应实例与配置的维度。"""
    settings = _settings(
        memory_vector_enabled=True,
        memory_embedding_provider="hash",
        memory_embedding_dim=32,
    )

    provider, error = build_embedder(settings)

    assert error == ""
    assert provider is not None
    assert provider.name == "hash"
    assert provider.dimension == 32


def test_unknown_provider_reports_an_error() -> None:
    """provider 名未知时返回 None 并给出含「未知」的错误。"""
    settings = _settings(
        memory_vector_enabled=True,
        memory_embedding_provider="does-not-exist",
    )

    provider, error = build_embedder(settings)

    assert provider is None
    assert "未知" in error


class _Response:
    """最小化的 HTTP 响应桩，供 `_post_json` 替换使用。"""

    def __init__(self, status_code=200, payload=None, text=""):
        """保存状态码、JSON 载荷与文本内容。"""
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        """返回预置的 JSON 载荷。"""
        return self._payload


def _remote_settings(**overrides) -> Settings:
    """构造启用远程向量服务的 Settings，可覆盖默认字段。"""
    values = {
        "memory_vector_enabled": True,
        "memory_embedding_provider": "remote",
        "memory_embedding_model": "remote-model",
        "memory_embedding_dim": 3,
        "memory_embedding_base_url": "https://example.test/v1",
        "memory_embedding_api_key": "secret-token",
        "memory_allow_remote_embeddings": True,
        "memory_embedding_batch_size": 2,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_remote_provider_posts_and_orders_by_index(monkeypatch) -> None:
    """远程调用落到 /embeddings，并按返回的 index 还原输入顺序；带 Bearer 头。"""
    calls = []

    def fake_post(url, payload, headers, timeout):
        """记录请求并返回乱序索引的向量，验证按 index 重排。"""
        calls.append((url, payload, headers, timeout))
        return _Response(
            payload={
                "data": [
                    {"index": 1, "embedding": [0.0, 1.0, 0.0]},
                    {"index": 0, "embedding": [1.0, 0.0, 0.0]},
                ]
            }
        )

    monkeypatch.setattr(embedding_module, "_post_json", fake_post)
    provider, error = build_embedder(_remote_settings())

    assert error == ""
    assert isinstance(provider, RemoteOpenAIEmbeddingProvider)
    vectors = provider.embed(["A", "B"])

    assert vectors == [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    assert calls[0][0] == "https://example.test/v1/embeddings"
    assert calls[0][1] == {"model": "remote-model", "input": ["A", "B"]}
    assert calls[0][2]["Authorization"] == "Bearer secret-token"


def test_remote_provider_batches_inputs(monkeypatch) -> None:
    """输入按配置的 batch size 切块提交。"""
    batches = []

    def fake_post(url, payload, headers, timeout):
        """记录每批输入并返回对应数量的向量。"""
        batches.append(payload["input"])
        return _Response(
            payload={
                "data": [
                    {"index": index, "embedding": [1.0, 0.0, 0.0]}
                    for index in range(len(payload["input"]))
                ]
            }
        )

    monkeypatch.setattr(embedding_module, "_post_json", fake_post)
    provider, _ = build_embedder(_remote_settings())

    provider.embed(["A", "B", "C"])

    assert batches == [["A", "B"], ["C"]]


def test_remote_provider_rejects_http_and_dimension_errors(monkeypatch) -> None:
    """HTTP 非 200 或返回维度与配置不符时抛 EmbeddingError。"""
    provider, _ = build_embedder(_remote_settings())

    monkeypatch.setattr(
        embedding_module,
        "_post_json",
        lambda *args, **kwargs: _Response(status_code=429, text="rate limited"),
    )
    with pytest.raises(EmbeddingError, match="429"):
        provider.embed(["A"])

    monkeypatch.setattr(
        embedding_module,
        "_post_json",
        lambda *args, **kwargs: _Response(
            payload={"data": [{"index": 0, "embedding": [1.0, 0.0]}]}
        ),
    )
    with pytest.raises(EmbeddingError, match="维度"):
        provider.embed(["A"])


def test_remote_requires_explicit_opt_in_and_safe_profile() -> None:
    """远程向量需显式允许、处于可信档位且配置 API key，否则拒绝。"""
    provider, error = build_embedder(
        _remote_settings(memory_allow_remote_embeddings=False)
    )
    assert provider is None
    assert "ALLOW_REMOTE" in error

    provider, error = build_embedder(
        _remote_settings(security_profile="untrusted")
    )
    assert provider is None
    assert "untrusted" in error

    provider, error = build_embedder(
        _remote_settings(memory_embedding_api_key="")
    )
    assert provider is None
    assert "API_KEY" in error


def test_remote_status_does_not_require_model_load() -> None:
    """状态查询只看配置，不触发模型加载，且不泄露 API key。"""
    ok, detail = embedding_status(_remote_settings())

    assert ok is True
    assert "remote" in detail
    assert "secret-token" not in detail
