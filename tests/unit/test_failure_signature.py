"""失败测试解析、失败签名与 repair 的测试选择。

这些函数决定了 repair 是「定向修一个失败」还是「把同一类修改重复到额度耗尽」。
"""

from __future__ import annotations

from ubismart.tools.testrun import (
    VerifyIssue,
    _selected_command,
    compute_failure_signature,
    parse_failed_tests,
)

PYTEST_FAILURE = """\
FAILED tests/test_discount.py::test_net - AssertionError: assert 100 == 90
FAILED tests/test_core.py::TestOrder::test_ship - KeyError: 'discount_bps'
1 failed, 1 passed in 0.03s
"""

UNITTEST_FAILURE = """\
FAIL: test_net (tests.test_discount.TestDiscount.test_net)
ERROR: test_ship (tests.test_core.TestOrder.test_ship)
"""


def test_parses_pytest_failed_nodeids() -> None:
    """从 pytest 输出解析 FAILED 行，得到含类路径的 nodeid。"""
    assert parse_failed_tests(PYTEST_FAILURE) == [
        "tests/test_discount.py::test_net",
        "tests/test_core.py::TestOrder::test_ship",
    ]


def test_parses_unittest_failed_ids() -> None:
    """从 unittest 输出解析 FAIL/ERROR 的 dotted 用例 id。"""
    assert parse_failed_tests(UNITTEST_FAILURE) == [
        "tests.test_discount.TestDiscount.test_net",
        "tests.test_core.TestOrder.test_ship",
    ]


def test_rejects_unsafe_nodeids() -> None:
    """含 ..、绝对路径或 shell 元字符的 nodeid 被丢弃。"""
    output = (
        "FAILED ../../evil.py::test_x - boom\n"
        "FAILED tests/x.py::test_y; rm -rf / - boom\n"
        "FAILED /abs/path.py::test_z - boom\n"
    )
    assert parse_failed_tests(output) == []


def test_signature_is_stable_across_line_numbers_and_addresses() -> None:
    """签名忽略行号与内存地址，只保留失败的本质。"""
    first = compute_failure_signature(
        status="failed",
        kind="tests",
        failed_tests=[],
        issues=[VerifyIssue(location="app/x.py:10", message="AssertionError: 1 != 2")],
    )
    second = compute_failure_signature(
        status="failed",
        kind="tests",
        failed_tests=[],
        issues=[
            VerifyIssue(
                location="app/x.py:42",
                message="AssertionError: 1 != 2 at 0xdeadbeef",
            )
        ],
    )
    assert first == second


def test_signature_changes_when_the_same_test_fails_differently() -> None:
    """同一用例失败原因不同则签名不同。"""
    test_id = ["tests/a.py::test_x"]
    a = compute_failure_signature(
        status="failed",
        kind="tests",
        failed_tests=test_id,
        issues=[VerifyIssue(location="app/x.py:10", message="AssertionError: 1 != 2")],
    )
    b = compute_failure_signature(
        status="failed",
        kind="tests",
        failed_tests=test_id,
        issues=[VerifyIssue(location="app/x.py:10", message="KeyError: 'discount_bps'")],
    )
    assert a != b


def test_signature_changes_when_a_different_test_fails() -> None:
    """失败的用例不同则签名不同。"""
    a = compute_failure_signature(
        status="failed",
        kind="tests",
        failed_tests=["tests/a.py::test_x"],
        issues=[],
    )
    b = compute_failure_signature(
        status="failed",
        kind="tests",
        failed_tests=["tests/b.py::test_y"],
        issues=[],
    )
    assert a != b


def test_signature_is_empty_when_verification_passed() -> None:
    """验证通过时签名为空。"""
    assert (
        compute_failure_signature(
            status="ok", kind="tests", failed_tests=[], issues=[]
        )
        == ""
    )


def test_selected_command_appends_safe_nodeids() -> None:
    """pytest 命令安全时，把 nodeid 追加到命令末尾。"""
    command = _selected_command(
        "python3 -m pytest -q",
        ("tests/test_x.py::test_a", "tests/test_x.py::TestB::test_c"),
    )
    assert command == (
        "python3 -m pytest -q tests/test_x.py::test_a "
        "tests/test_x.py::TestB::test_c"
    )


def test_selected_command_refuses_unsafe_nodeids() -> None:
    """含越界或注入字符的 nodeid 拒绝选择，返回空串。"""
    assert _selected_command("python3 -m pytest -q", ("../../evil.py::test",)) == ""
    assert _selected_command("python3 -m pytest -q", ("tests/x.py::a; rm -rf /",)) == ""


def test_selected_command_ignores_non_pytest_commands() -> None:
    """非 pytest 或 heredoc 命令不做定向选择。"""
    assert _selected_command("cargo test", ("tests/a.py::test_x",)) == ""
    assert _selected_command("python3 - <<'__AGENT_SYNTAX__'", ("a.py::x",)) == ""
