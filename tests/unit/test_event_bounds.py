"""SSE 事件字段的大小上限。"""

from __future__ import annotations

from ubismart.runtime.event_map import _bounded_args, _bounded_diff


def test_bounded_args_truncates_large_string_fields() -> None:
    args = _bounded_args({"path": "a.py", "content": "x" * 100_000})

    assert args["path"] == "a.py"
    assert len(args["content"]) <= 2_100
    assert "已截断" in args["content"]


def test_bounded_args_caps_total_size() -> None:
    args = _bounded_args({f"k{i}": "x" * 2_000 for i in range(20)})

    assert sum(len(str(value)) for value in args.values()) <= 20_000
    assert any(value == "…（已截断）" for value in args.values())


def test_bounded_diff_truncates_large_diff() -> None:
    diff = _bounded_diff("x" * 100_000)

    assert len(diff) <= 64_100
    assert "diff 已截断" in diff
