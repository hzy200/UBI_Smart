"""知识检索的 embedding 适配：provider 选择、缓存与相似度。

验证 lexical 模式不建 provider、hash 后端无需网络、remote 后端受开关门控，
以及 embed_texts 的缓存、provider 出错返回 None、cosine 对零向量的处理，
还有构造 provider 时不污染原配置。
"""

from __future__ import annotations

from ubismart.config import Settings
from ubismart.knowledge.embedding import (
    cosine,
    embed_texts,
    make_knowledge_embedder,
)


def test_lexical_mode_does_not_build_a_provider() -> None:
    """纯词汇模式下不创建向量 provider，也不报错。"""
    settings = Settings(
        _env_file=None,
        knowledge_search_mode="lexical",
        knowledge_embedding_provider="hash",
    )
    provider, error = make_knowledge_embedder(settings)
    assert provider is None
    assert error == ""


def test_hash_provider_is_available_without_network() -> None:
    """hash 后端无需网络即可构建，且不报错。"""
    settings = Settings(
        _env_file=None,
        knowledge_search_mode="vector",
        knowledge_embedding_provider="hash",
        memory_embedding_dim=16,
    )
    provider, error = make_knowledge_embedder(settings)
    assert provider is not None
    assert error == ""


def test_remote_provider_stays_gated() -> None:
    """未允许远程 embedding 时拒绝构建 remote provider，并提示对应开关。"""
    settings = Settings(
        _env_file=None,
        knowledge_search_mode="vector",
        knowledge_embedding_provider="remote",
        memory_allow_remote_embeddings=False,
    )
    provider, error = make_knowledge_embedder(settings)
    assert provider is None
    assert "AGENT_MEMORY_ALLOW_REMOTE_EMBEDDINGS" in error


class _CountingEmbedder:
    """记录 embed 调用次数的假 provider。"""

    model = "counting"

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    def embed(self, texts: list[str]) -> list[list[float]]:
        """计数并返回基于文本长度的确定性向量。"""
        self.calls += 1
        return [[float(len(text)), 1.0] for text in texts]


def test_embed_texts_caches_by_provider_and_text() -> None:
    """相同 provider+文本的重复请求命中缓存，provider 只调一次。"""
    provider = _CountingEmbedder()

    first = embed_texts(provider, ["alpha", "beta"])
    second = embed_texts(provider, ["alpha", "beta"])

    assert first == second
    assert provider.calls == 1


def test_cosine_handles_zero_vectors() -> None:
    """相同向量相似度为 1，零向量相似度为 0（不除零）。"""
    assert cosine([1.0, 0.0], [1.0, 0.0]) == 1.0
    assert cosine([0.0, 0.0], [1.0, 0.0]) == 0.0


def test_embed_texts_returns_none_on_provider_error() -> None:
    """provider 抛错时返回 None（让上游回退），而不是把异常抛出。"""
    class _Boom:
        """总是抛错的假 provider。"""
        model = "boom"

        def embed(self, texts: list[str]) -> list[list[float]]:
            """抛出运行时错误以模拟 provider 故障。"""
            raise RuntimeError("down")

    assert embed_texts(_Boom(), ["x"]) is None


def test_settings_clone_does_not_mutate_original() -> None:
    """构建 provider 内部克隆配置，不就地改写调用方传入的 settings。"""
    settings = Settings(
        _env_file=None,
        knowledge_search_mode="vector",
        knowledge_embedding_provider="hash",
    )
    make_knowledge_embedder(settings)
    assert settings.memory_vector_enabled is False
