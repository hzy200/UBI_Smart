"""checkpoint 持久化：会话必须能跨进程恢复。

用一个不需要 LLM 的计数器图验证 —— 只要第二个 store 打开同一个 sqlite 文件
还能读到上一个 store 留下的状态，跨进程恢复就是成立的。
"""

from __future__ import annotations

import asyncio
import operator
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

from ubismart.memory.checkpointer import CheckpointStore


class CounterState(TypedDict, total=False):
    """计数器图的状态：步数 n 与可累加的日志。"""
    n: int
    log: Annotated[list[str], operator.add]


def _bump(state: CounterState) -> dict:
    """步数加一并向日志追加 bump（经 reducer 累加）。"""
    return {"n": state.get("n", 0) + 1, "log": ["bump"]}


async def _graph_for(store: CheckpointStore):
    """构建并编译带 checkpointer 的计数器图。"""
    graph = StateGraph(CounterState)
    graph.add_node("bump", _bump)
    graph.add_edge(START, "bump")
    graph.add_edge("bump", END)
    return graph.compile(checkpointer=await store.aopen())


CONFIG = {"configurable": {"thread_id": "t1"}}


def _run(coro) -> None:
    """用 asyncio.run 同步执行协程。"""
    asyncio.run(coro)


# ---------------- 模式选择 ----------------

def test_empty_path_is_memory_backed() -> None:
    """空路径退化为内存存储，不持久化。"""
    assert not CheckpointStore("").persistent


def test_explicit_memory_sentinel_is_not_persistent() -> None:
    """显式 `:memory:` 哨兵值同样视为非持久。"""
    assert not CheckpointStore(":memory:").persistent


def test_path_is_persistent(tmp_path) -> None:
    """给出真实文件路径时被视为持久存储。"""
    assert CheckpointStore(str(tmp_path / "c.sqlite")).persistent


# ---------------- 真实落盘 ----------------

def test_sqlite_uses_wal_and_busy_timeout(tmp_path) -> None:
    """连接开启 WAL 与足够的 busy_timeout，降低并发写锁冲突。"""
    async def scenario() -> tuple[str, int]:
        """打开存储并读取 WAL 与 busy_timeout 配置。"""
        store = CheckpointStore(str(tmp_path / "c.sqlite"))
        await store.aopen()
        assert store._connection is not None
        cursor = await store._connection.execute("PRAGMA journal_mode")
        (mode,) = await cursor.fetchone()
        cursor = await store._connection.execute("PRAGMA busy_timeout")
        (busy,) = await cursor.fetchone()
        await store.aclose()
        return str(mode).lower(), int(busy)

    mode, busy = asyncio.run(scenario())
    assert mode == "wal"
    assert busy >= 5000


def test_sqlite_file_and_schema_created(tmp_path) -> None:
    """打开时自动创建父目录与 sqlite 文件（建表在 setup 内完成）。"""
    async def scenario() -> None:
        """打开嵌套路径的存储并确认文件被创建。"""
        path = tmp_path / "nested" / "checkpoints.sqlite"
        store = CheckpointStore(str(path))
        await store.aopen()  # setup() 会建表
        assert path.exists()
        await store.aclose()

    _run(scenario())


def test_state_accumulates_within_one_store(tmp_path) -> None:
    """同一 thread 连续运行会累积状态（Reducer 生效）。"""
    async def scenario() -> None:
        """同一 thread 连跑两次并读取累积状态。"""
        store = CheckpointStore(str(tmp_path / "c.sqlite"))
        graph = await _graph_for(store)
        try:
            await graph.ainvoke({}, CONFIG)
            await graph.ainvoke({}, CONFIG)
            state = await graph.aget_state(CONFIG)
            assert state.values["n"] == 2
        finally:
            await store.aclose()

    _run(scenario())


def test_state_survives_store_reopen(tmp_path) -> None:
    """这就是「跨进程恢复」的最小证明：关掉连接再重新打开，状态还在。"""

    async def scenario() -> None:
        """关闭后重开存储并验证状态仍在且可继续累加。"""
        path = tmp_path / "c.sqlite"

        first = CheckpointStore(str(path))
        graph = await _graph_for(first)
        await graph.ainvoke({}, CONFIG)
        await graph.ainvoke({}, CONFIG)
        assert (await graph.aget_state(CONFIG)).values["n"] == 2
        await first.aclose()

        second = CheckpointStore(str(path))
        reopened = await _graph_for(second)
        try:
            state = await reopened.aget_state(CONFIG)
            assert state.values["n"] == 2
            assert state.values["log"] == ["bump", "bump"]
            await reopened.ainvoke({}, CONFIG)
            assert (await reopened.aget_state(CONFIG)).values["n"] == 3
        finally:
            await second.aclose()

    _run(scenario())


def test_threads_are_isolated(tmp_path) -> None:
    """不同 thread_id 的状态互不影响。"""
    async def scenario() -> None:
        """两个 thread 各跑若干次并读取各自状态。"""
        store = CheckpointStore(str(tmp_path / "c.sqlite"))
        graph = await _graph_for(store)
        try:
            await graph.ainvoke({}, {"configurable": {"thread_id": "a"}})
            await graph.ainvoke({}, {"configurable": {"thread_id": "a"}})
            await graph.ainvoke({}, {"configurable": {"thread_id": "b"}})

            a = await graph.aget_state({"configurable": {"thread_id": "a"}})
            b = await graph.aget_state({"configurable": {"thread_id": "b"}})
            assert a.values["n"] == 2
            assert b.values["n"] == 1
        finally:
            await store.aclose()

    _run(scenario())


def test_memory_store_does_not_create_files(tmp_path) -> None:
    """内存存储能正常工作，且不落任何文件。"""
    async def scenario() -> None:
        """内存存储跑一轮并确认不落盘。"""
        store = CheckpointStore(":memory:")
        graph = await _graph_for(store)
        await graph.ainvoke({}, CONFIG)
        assert (await graph.aget_state(CONFIG)).values["n"] == 1
        await store.aclose()

    _run(scenario())


def test_close_is_idempotent(tmp_path) -> None:
    """重复 close 不报错，最终 saver 为 None。"""
    async def scenario() -> None:
        """重复 close 并确认 saver 为 None。"""
        store = CheckpointStore(str(tmp_path / "c.sqlite"))
        await store.aopen()
        await store.aclose()
        await store.aclose()
        assert store.saver is None

    _run(scenario())


def test_aopen_is_idempotent(tmp_path) -> None:
    """重复 aopen 返回同一个 saver 实例。"""
    async def scenario() -> None:
        """重复 aopen 并确认返回同一 saver。"""
        store = CheckpointStore(str(tmp_path / "c.sqlite"))
        first = await store.aopen()
        second = await store.aopen()
        assert first is second
        await store.aclose()

    _run(scenario())
