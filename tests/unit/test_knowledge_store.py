"""知识产物存储与确定性检索。

验证 DocIndex/Claims/Contract 等产物的落盘与检索、artifact id 不能越界到
run 目录外，以及词法/向量两种检索模式对 embedder 的依赖差异。
"""

from __future__ import annotations

from typing import Any

import pytest

from ubismart.knowledge import store as store_module
from ubismart.knowledge.store import KnowledgeStore
from ubismart.sandbox.fs import SandboxFsError


class _FakeFs:
    """内存文件系统桩，替掉真实 SandboxFs，避免依赖 WSL。"""

    def __init__(self, sandbox: Any, root: str) -> None:
        """保存根目录并初始化内存文件表。"""
        self.root = root
        self.files: dict[str, str] = {}

    def write_text(self, path: str, content: str) -> int:
        """写入内存文件并返回长度。"""
        self.files[path] = content
        return len(content)

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """读取内存文件，缺失时抛沙箱错误。"""
        if path not in self.files:
            raise SandboxFsError("missing")
        return self.files[path]

    def list_dir(
        self, path: str, *, max_depth: int = 1, limit: int = 200
    ) -> list[tuple[str, str]]:
        """列出该目录下的直属文件。"""
        prefix = path.rstrip("/") + "/"
        names = [
            key[len(prefix) :]
            for key in self.files
            if key.startswith(prefix) and "/" not in key[len(prefix) :]
        ]
        return [("f", name) for name in sorted(names)]


def _store(monkeypatch: pytest.MonkeyPatch) -> KnowledgeStore:
    """注入假文件系统并返回知识库实例。"""
    fake = _FakeFs(object(), "/ws")

    def _factory(sandbox: Any, root: str) -> _FakeFs:
        """记录根目录并返回共享的假文件系统。"""
        fake.root = root
        return fake

    monkeypatch.setattr(store_module, "SandboxFs", _factory)
    store = KnowledgeStore(object(), "/ws")  # type: ignore[arg-type]
    store._fake = fake  # type: ignore[attr-defined]
    return store


def _seed(store: KnowledgeStore) -> None:
    """写入一条文档索引与一条结论供检索测试。"""
    assert store.save_doc_index(
        "run-1",
        "doc-1",
        documents=[{"path": "a.pdf", "pages": 3, "status": "complete"}],
        chunks=[
            {
                "chunk_id": "c1",
                "path": "a.pdf",
                "anchor": "page=1",
                "text": "折扣逻辑位于 pricing.py",
            },
            {
                "chunk_id": "c2",
                "path": "a.pdf",
                "anchor": "page=2",
                "text": "报表导出使用 revenue_cents",
            },
        ],
        summary="折扣与报表",
    )
    assert store.save_claims(
        "run-1",
        "doc-1",
        [
            {
                "claim": "折扣在 pricing 模块",
                "evidence_path": "a.pdf",
                "anchor": "page=1",
                "quote": "折扣逻辑位于 pricing.py",
            }
        ],
    )


def test_save_search_and_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """保存后的 doc 与 claims 都能被检索命中，read 还能按选择器取回。"""
    store = _store(monkeypatch)
    _seed(store)

    results = store.search("run-1", "折扣", top_k=4)
    assert results
    assert {item["kind"] for item in results} >= {"doc", "claims"}
    assert any("pricing.py" in item["text"] for item in results)

    payload = store.read("run-1", "doc", "doc-1", selector="折扣")
    assert payload["total"] == 1
    assert payload["items"][0]["anchor"] == "page=1"


def test_artifact_ids_cannot_escape_the_run_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """带 `..` 的 artifact id 被规范化，写入仍落在本 run 的知识目录下。"""
    store = _store(monkeypatch)
    _seed(store)

    assert store.load("run-1", "doc", "../../etc/passwd") is None
    rel = store.save("run-1", "doc", "../../etc/passwd", {"x": 1})
    assert ".." not in rel
    assert rel.startswith(".agent/artifacts/knowledge/")


class _FakeEmbedder:
    """按是否包含关键词给出两维向量的假 embedder，供向量检索测试。"""

    model = "fake-vector"

    def embed(self, texts: list[str]) -> list[list[float]]:
        """按是否含关键词返回可区分的向量。"""
        return [
            [1.0, 0.0] if "折扣" in text else [0.0, 1.0]
            for text in texts
        ]


def test_vector_search_uses_the_embedder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """向量模式注入 embedder 后返回带 vector_score 的结果，且最相关者排前。"""
    store = _store(monkeypatch)
    _seed(store)

    results = store.search(
        "run-1",
        "折扣",
        top_k=4,
        mode="vector",
        embedder=_FakeEmbedder(),
    )

    assert results
    assert "pricing.py" in results[0]["text"]
    assert results[0]["vector_score"] > 0


def test_lexical_mode_does_not_require_an_embedder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """向量模式未提供 embedder 时返回空，而不是报错或退化成词法。"""
    store = _store(monkeypatch)
    _seed(store)

    assert store.search("run-1", "折扣", mode="vector") == []


def test_contract_artifact_is_searchable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """变更契约作为结构化产物可被检索，read 能取回原始 request 字段。"""
    store = _store(monkeypatch)
    store.save(
        "run-1",
        "contract",
        "change",
        {
            "request": "修改折扣接口",
            "interfaces": [{"name": "apply_discount"}],
            "waves": [
                {"stage": 0, "files": ["pkg/pricing.py"]},
                {"stage": 1, "files": ["pkg/api.py"]},
            ],
            "affected_tests": ["tests/test_pricing.py"],
        },
    )

    results = store.search("run-1", "apply_discount", kind="contract")
    assert results
    assert results[0]["kind"] == "contract"

    payload = store.read("run-1", "contract", "change")
    assert payload["items"][0]["request"] == "修改折扣接口"


def test_missing_artifact_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """查询不存在的 run/产物时返回空结果，而不是抛错。"""
    store = _store(monkeypatch)

    assert store.search("run-x", "anything") == []
    payload = store.read("run-x", "doc", "missing")
    assert payload["items"] == []


def test_hybrid_uses_rrf_and_honors_score_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """hybrid 走 RRF 融合；绝对下限能过滤全部低分结果。"""
    store = _store(monkeypatch)
    _seed(store)

    results = store.search(
        "run-1",
        "折扣",
        top_k=4,
        mode="hybrid",
        embedder=_FakeEmbedder(),
    )
    assert results
    assert "pricing.py" in results[0]["text"]

    assert store.search("run-1", "折扣", min_score=999.0) == []
