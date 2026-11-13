"""记忆注入上限与 worker 二级筛选。"""

from __future__ import annotations

from ubismart.llm.prompts import bounded_memories
from ubismart.orchestrator.workers import _run_memories, _search_memories


def test_bounded_memories_caps_items_and_chars() -> None:
    facts = [f"fact {index}" for index in range(10)]

    out = bounded_memories(facts)

    assert len(out) == 5
    assert sum(len(item) for item in out) <= 1_000


def test_worker_memory_secondary_filter_keeps_only_relevant() -> None:
    cached = [
        "这个仓库用 pytest 跑测试",
        "不要动 legacy/ 目录",
    ]

    out = _search_memories(cached, {"goal": "pytest 测试怎么跑"})

    assert out == ["这个仓库用 pytest 跑测试"]


def test_worker_memory_without_overlap_injects_nothing() -> None:
    assert (
        _search_memories(["提交信息用中文"], {"goal": "调整布局"}) == []
    )


def test_run_memory_cache_reuses_one_search() -> None:
    class _Memory:
        def __init__(self) -> None:
            self.calls = 0

        def search(self, query: str, limit: int) -> list[str]:
            self.calls += 1
            return [f"{query} 相关事实"]

    memory = _Memory()
    cache: dict[str, list[str]] = {}

    first = _run_memories(memory, cache, "同一个请求", 5)
    second = _run_memories(memory, cache, "同一个请求", 5)

    assert first == second
    assert memory.calls == 1
