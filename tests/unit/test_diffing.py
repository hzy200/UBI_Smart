"""统一 diff 生成与增删行统计。"""

from __future__ import annotations

from ubismart.protocol.diffing import count_changes, unified_diff


def test_identical_content_has_no_diff() -> None:
    """相同内容不产生 diff。"""
    assert unified_diff("a\n", "a\n", "x.py") == ""


def test_diff_has_standard_headers() -> None:
    """diff 带 a/ b/ 标准头与增删行。"""
    diff = unified_diff("a\n", "b\n", "x.py")
    assert "--- a/x.py" in diff
    assert "+++ b/x.py" in diff
    assert "-a" in diff and "+b" in diff


def test_handles_missing_trailing_newline() -> None:
    """缺行尾换行时仍正确输出新增行。"""
    diff = unified_diff("a", "ab", "x.py")
    assert "+ab" in diff.replace("\\ No newline at end of file", "").replace("\n", "")


def test_empty_to_content() -> None:
    """空内容到有内容只产生新增行。"""
    diff = unified_diff("", "new\n", "x.py")
    assert "+new" in diff


def test_content_to_empty() -> None:
    """有内容到空只产生删除行。"""
    diff = unified_diff("gone\n", "", "x.py")
    assert "-gone" in diff


def test_count_changes_ignores_file_headers() -> None:
    """不跳过 +++ / --- 的话，每条 diff 都会虚增两行。"""
    diff = unified_diff("a\n", "b\n", "x.py")
    added, removed = count_changes(diff)
    assert (added, removed) == (1, 1)


def test_count_changes_multi_line() -> None:
    """多行增删计数正确。"""
    diff = unified_diff("a\nb\nc\n", "a\nB\nc\nD\n", "x.py")
    added, removed = count_changes(diff)
    assert added == 2
    assert removed == 1


def test_count_changes_on_empty_diff() -> None:
    """空 diff 计为 0/0。"""
    assert count_changes("") == (0, 0)
