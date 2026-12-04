"""记忆注入上限与 worker 二级筛选。"""

from __future__ import annotations

from ubismart.llm.prompts import bounded_memories
from ubismart.orchestrator.workers import _run_memories, _search_memories


def test_bounded_memories_caps_items_and_chars() -> None:
    """注入记忆受条数与总字符双上限约束，避免挤占上下文。"""
    facts = [f"fact {index}" for index in range(10)]

    out = bounded_memories(facts)

    assert len(out) == 5
    assert sum(len(item) for item in out) <= 1_000


def test_worker_memory_secondary_filter_keeps_only_relevant() -> None:
    """worker 在缓存命中后还要做二级筛选，只保留与目标有词面重叠的条目。"""
    cached = [
        "这个仓库用 pytest 跑测试",
        "不要动 legacy/ 目录",
    ]

    out = _search_memories(cached, {"goal": "pytest 测试怎么跑"})

    assert out == ["这个仓库用 pytest 跑测试"]


def test_worker_memory_without_overlap_injects_nothing() -> None:
    """与目标毫无重叠时不注入任何记忆，宁缺毋滥。"""
    assert (
        _search_memories(["提交信息用中文"], {"goal": "调整布局"}) == []
    )


def test_run_memory_cache_reuses_one_search() -> None:
    """同一请求在 run 内只检索一次，后续命中缓存。"""

    class _Memory:
        """可计数的记忆后端桩，用于验证 run 内检索缓存。"""
        def __init__(self) -> None:
            """初始化调用计数，供缓存复用断言。"""
            self.calls = 0

        def search(self, query: str, limit: int) -> list[str]:
            """记录检索次数并回显查询，模拟可计数的记忆后端。"""
            self.calls += 1
            return [f"{query} 相关事实"]

    memory = _Memory()
    cache: dict[str, list[str]] = {}

    first = _run_memories(memory, cache, "同一个请求", 5)
    second = _run_memories(memory, cache, "同一个请求", 5)

    assert first == second
    assert memory.calls == 1
