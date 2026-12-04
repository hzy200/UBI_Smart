"""SSE 事件字段的大小上限。"""

from __future__ import annotations

from ubismart.runtime.event_map import _bounded_args, _bounded_diff


def test_bounded_args_truncates_large_string_fields() -> None:
    """单个超长字符串字段被截断并加标记，短字段原样保留。"""
    args = _bounded_args({"path": "a.py", "content": "x" * 100_000})

    assert args["path"] == "a.py"
    assert len(args["content"]) <= 2_100
    assert "已截断" in args["content"]


def test_bounded_args_caps_total_size() -> None:
    """参数总体积受限，超出部分替换为截断标记。"""
    args = _bounded_args({f"k{i}": "x" * 2_000 for i in range(20)})

    assert sum(len(str(value)) for value in args.values()) <= 20_000
    assert any(value == "…（已截断）" for value in args.values())


def test_bounded_diff_truncates_large_diff() -> None:
    """超大 diff 被截断并加标记。"""
    diff = _bounded_diff("x" * 100_000)

    assert len(diff) <= 64_100
    assert "diff 已截断" in diff
