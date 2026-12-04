"""混合检索：BM25 + 向量 RRF，以及失败回退。

验证词汇检索与向量检索合并后能召回「语义相近但字面不同」的事实，
并在 embedding 失败/未启用/查询含密钥时回退到纯 BM25 或直接拒发，
同时索引随增删同步维护。
"""

from __future__ import annotations

from ubismart.config import Settings
from ubismart.memory.embeddings import EmbeddingError
from ubismart.memory.longterm import LayeredMemory, LongTermMemory
from ubismart.memory.semantic import SemanticMemory
from ubismart.sandbox.fs import SandboxFsError


class _FakeFs:
    """内存版假文件系统，缺失路径抛 SandboxFsError。"""

    def __init__(self) -> None:
        """初始化空的内存文件表。"""
        self.files: dict[str, str] = {}

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """读取内存文件；缺失时抛 SandboxFsError。"""
        if path not in self.files:
            raise SandboxFsError("not found")
        return self.files[path]

    def write_text(self, path: str, content: str) -> None:
        """写入内存文件表。"""
        self.files[path] = content


class _ControlledEmbedder:
    """可控的假 embedder：按关键词返回不同方向向量，或按 fail 抛错。"""

    name = "fake"
    model = "fake-v1"
    dimension = 2

    def __init__(self, *, fail: bool = False) -> None:
        """保存是否模拟失败的开关。"""
        self.fail = fail

    def embed(self, texts: list[str]) -> list[list[float]]:
        """按关键词返回方向向量，或按开关抛错。"""
        if self.fail:
            raise EmbeddingError("provider down")
        vectors: list[list[float]] = []
        for text in texts:
            if str(text).strip() == "pytest":
                vectors.append([1.0, 0.0])
            elif "pytest" in text:
                vectors.append([0.0, 1.0])
            elif "向量" in text:
                vectors.append([1.0, 0.0])
            else:
                vectors.append([0.0, 1.0])
        return vectors


def _settings() -> Settings:
    """构造测试配置：向量召回 Top N = 10，忽略 .env。"""
    return Settings(_env_file=None, memory_vector_top_n=10)


def _memory(embedder: _ControlledEmbedder, *, enabled: bool = True):
    """构造叠在假 fs 上的分层记忆 + 语义记忆（可关闭向量）。"""
    fs = _FakeFs()
    layered = LayeredMemory(LongTermMemory(fs, "/work"))  # type: ignore[arg-type]
    memory = SemanticMemory(
        layered,
        _settings(),
        embedder=embedder if enabled else None,
    )
    return memory, fs


def test_hybrid_search_includes_vector_only_fact() -> None:
    """字面不含关键词但语义相近的事实，只有混合检索能召回。"""
    memory, _ = _memory(_ControlledEmbedder())
    memory.add("pytest 测试")
    memory.add("向量命中")

    lexical_only = memory.layered.search("pytest", 2)
    assert lexical_only == ["pytest 测试"]

    hits = memory.search("pytest", 2)
    assert set(hits) == {"pytest 测试", "向量命中"}


def test_embedding_failure_falls_back_to_bm25() -> None:
    """embedding 失败时回退到纯 BM25，并记录 last_error。"""
    memory, _ = _memory(_ControlledEmbedder(fail=True))
    memory.add("pytest 测试")
    memory.add("向量命中")

    assert memory.search("pytest", 2) == ["pytest 测试"]
    assert memory.last_error


def test_disabled_vector_is_pure_bm25() -> None:
    """未提供 embedder 时只走词汇检索。"""
    memory, _ = _memory(_ControlledEmbedder(), enabled=False)
    memory.add("pytest 测试")
    memory.add("向量命中")

    assert memory.search("pytest", 2) == ["pytest 测试"]


def test_add_indexes_and_remove_prunes_vectors() -> None:
    """add 同步建向量索引，remove 后事实数与向量数一并减少。"""
    memory, _ = _memory(_ControlledEmbedder())
    memory.add("pytest 测试")
    memory.add("向量命中")

    status = memory.status(scope="project")
    project = status["scopes"]["project"]
    assert project["facts"] == 2
    assert project["vectors"] == 2

    memory.remove(1, scope="project")
    status = memory.status(scope="project")
    assert status["scopes"]["project"]["facts"] == 1
    assert status["scopes"]["project"]["vectors"] == 1


def test_remote_query_with_secret_is_not_sent() -> None:
    """查询里含密钥时拒绝发往远程 embedder，且记录原因。"""
    class _RemoteRecorder(_ControlledEmbedder):
        """记录发往 embedder 的文本的远程桩。"""
        name = "remote"

        def __init__(self) -> None:
            """初始化调用记录并调用父类构造。"""
            super().__init__()
            self.calls: list[list[str]] = []

        def embed(self, texts: list[str]) -> list[list[float]]:
            """记录文本后复用父类向量逻辑。"""
            self.calls.append(list(texts))
            return super().embed(texts)

    memory, _ = _memory(_ControlledEmbedder())
    memory.add("pytest 测试")
    remote = _RemoteRecorder()
    memory.embedder = remote

    memory.search("api_key=sk-abcdefghijklmnopqrstuvwxyz", 2)

    assert remote.calls == []
    assert "密钥" in memory.last_error


def test_reindex_force_rebuilds_vectors() -> None:
    """force 重建为所有事实重新生成向量并返回统计。"""
    memory, _ = _memory(_ControlledEmbedder())
    memory.add("pytest 测试")

    result = memory.reindex(scope="project", force=True)

    assert result["project"]["indexed"] == 1
    assert result["project"]["facts"] == 1
