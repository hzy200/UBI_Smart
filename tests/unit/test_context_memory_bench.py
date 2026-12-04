"""上下文/记忆专项基准的回归护栏。

基准本身是 `tests/eval/context_memory_bench.py`（确定性、无需 WSL/模型）。
这里只钉住几条不能退化的指标，避免标尺自己坏掉。
"""

from __future__ import annotations

from tests.eval.context_memory_bench import memory_benchmark, trim_benchmark


def test_long_session_compaction_keeps_task_facts() -> None:
    """长会话压缩后任务事实必须全部保留，同时确实把上下文压小。

    仅保留率高但没压缩（compression≈1）不算通过，因此还要断言压缩比与
    预算未超，防止基准退化成一个不做事的空实现。
    """
    result = trim_benchmark()
    assert result["retention"] == 1.0
    assert result["missing"] == []
    # 压缩必须真的发生，否则「保持率 100%」没有意义
    assert result["compression"] > 0.5
    assert result["under_token_budget"]


def test_memory_recall_and_safety_behaviours() -> None:
    """记忆检索的召回率与安全语义（降级、冲突覆盖、过期过滤）都不能退步。

    检索是纯词法的，允许个别语义改写查询未命中，因此召回门槛设为 0.9；
    其余三项是布尔护栏，任一为 False 都说明安全语义失效。
    """
    result = memory_benchmark(limit=5)
    # 纯词法检索，允许个别语义改写查询未命中
    assert result["recall_at_k"] >= 0.9
    assert result["fallback_on_no_match"] is True
    assert result["conflict_replaced"] is True
    assert result["expiry_filtered"] is True
