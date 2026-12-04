"""错误解析：把测试/编译输出抽成「位置 + 消息」。

样本取自真实 pytest / mypy / gcc 的输出格式。解析错了的代价是
模型拿到错的定位，去改一个不存在的地方。
"""

from __future__ import annotations

from ubismart.config import Settings
from ubismart.sandbox.wsl_exec import ExecResult
from ubismart.tools.artifacts import unpack
from ubismart.tools.testrun import (
    VerifyResult,
    _selected_command,
    build_test_tool,
    detect_test_command,
    extract_summary,
    parse_issues,
)

PYTEST_FAILURE = """\
============================= test session starts =============================
collected 2 items

tests/test_math.py .F                                                    [100%]

================================== FAILURES ===================================
__________________________________ test_add ___________________________________

    def test_add():
>       assert add(1, 1) == 3
E       assert 2 == 3

tests/test_math.py:5: AssertionError
=========================== short test summary info ============================
FAILED tests/test_math.py::test_add - assert 2 == 3
========================= 1 failed, 1 passed in 0.03s =========================
"""

MYPY_OUTPUT = """\
src/app.py:12:5: error: Incompatible return value type (got "int", expected "str")
src/app.py:20:1: error: Missing return statement
Found 2 errors in 1 file (checked 3 source files)
"""

GCC_OUTPUT = """\
main.c:5:9: error: 'undeclared' undeclared (first use in this function)
main.c:7:3: warning: unused variable 'x'
"""

# 沙箱里 python3 自带 unittest（没装 pytest），这是最可能实际遇到的格式
UNITTEST_FAILURE = """\
F
======================================================================
FAIL: test_add (test_calc.TestCalc.test_add)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/tmp/verifyprobe/test_calc.py", line 6, in test_add
    self.assertEqual(add(1, 1), 2)
AssertionError: 0 != 2

----------------------------------------------------------------------
Ran 1 test in 0.000s

FAILED (failures=1)
"""

UNITTEST_OK = """\
.
----------------------------------------------------------------------
Ran 1 test in 0.000s

OK
"""


# ---------------- pytest ----------------

def test_parses_pytest_failure_with_assertion_line() -> None:
    """pytest 失败能定位到断言所在的行号，并带上断言内容。"""
    issues = parse_issues(PYTEST_FAILURE)
    locations = {i.location for i in issues}
    assert "tests/test_math.py:5" in locations
    assert any("assert 2 == 3" in i.message for i in issues)


def test_parses_pytest_failed_summary_line() -> None:
    """short test summary 里的失败行也能被解析成 issue。"""
    issues = parse_issues(PYTEST_FAILURE)
    summary_hits = [i for i in issues if "test_add" in i.location]
    assert summary_hits
    assert "assert 2 == 3" in summary_hits[0].message


def test_does_not_duplicate_the_same_failure() -> None:
    """同一个失败会同时出现在断言行和 FAILED 摘要里，不该记两条一样的。"""
    issues = parse_issues(PYTEST_FAILURE)
    messages = [i.message for i in issues if i.message.startswith("assert 2 == 3")]
    assert len(messages) == 1


def test_pytest_summary_is_extracted() -> None:
    """从输出里抽出 pytest 的通过/失败计数摘要。"""
    assert "1 failed, 1 passed" in extract_summary(PYTEST_FAILURE)


# ---------------- unittest / Python traceback ----------------

def test_parses_unittest_traceback_location() -> None:
    """unittest 回溯定位到源码行，并保留出错的那句源码。"""
    issues = parse_issues(UNITTEST_FAILURE)
    assert issues[0].location == "/tmp/verifyprobe/test_calc.py:6"
    # 源码行比「in test_add」有用得多 —— 模型据此知道是哪一句出错
    assert "assertEqual" in issues[0].message


def test_parses_unittest_exception_reason() -> None:
    """异常类型与原因（如 AssertionError: 0 != 2）也作为消息的一部分。"""
    issues = parse_issues(UNITTEST_FAILURE)
    assert any("AssertionError: 0 != 2" in i.message for i in issues)


def test_unittest_summary_is_extracted() -> None:
    """unittest 的 OK / FAILED 结束行作为摘要。"""
    assert extract_summary(UNITTEST_FAILURE) == "FAILED (failures=1)"
    assert extract_summary(UNITTEST_OK) == "OK"


def test_unittest_success_has_no_issues() -> None:
    """全部通过时不应解析出任何问题。"""
    assert parse_issues(UNITTEST_OK) == []


# ---------------- 编译器风格 ----------------

def test_parses_located_errors() -> None:
    """mypy/编译器风格的 `file:line:col: error:` 解析成带位置的 issue。"""
    issues = parse_issues(MYPY_OUTPUT)
    assert [i.location for i in issues] == ["src/app.py:12", "src/app.py:20"]
    assert "Incompatible return value" in issues[0].message


def test_parses_c_error_with_column() -> None:
    """带列号的 C 编译错误定位到 `file:line`（列号不进 location）。"""
    issues = parse_issues(GCC_OUTPUT)
    assert issues[0].location == "main.c:5"
    assert "undeclared" in issues[0].message


def test_no_issues_on_clean_output() -> None:
    """干净的成功输出不误报问题。"""
    assert parse_issues("3 passed in 0.01s\n") == []


def test_falls_back_to_assertion_lines_when_no_location() -> None:
    """只有断言细节、没有定点信息时才用兜底路径。"""
    issues = parse_issues("E   AssertionError: boom\nE   assert 1 == 2\n")
    assert len(issues) == 2
    assert all(i.location == "" for i in issues)


def test_issue_list_is_capped() -> None:
    """问题数量有上限，避免把一屏之外的大量错误全塞进反馈。"""
    output = "\n".join(f"src/f{i}.py:1: error: problem {i}" for i in range(100))
    assert len(parse_issues(output)) <= 20


def test_long_messages_are_truncated() -> None:
    """单条消息过长时截断，防止单帧过大。"""
    issues = parse_issues(f"src/a.py:1: error: {'x' * 1000}")
    assert len(issues[0].message) <= 400


def test_multiline_messages_are_collapsed() -> None:
    """多行消息折叠成单行，便于回灌给模型时排版稳定。"""
    issues = parse_issues("src/a.py:1: error: 第一行\n  第二行\n")
    assert "\n" not in issues[0].message


# ---------------- VerifyResult 渲染 ----------------

def test_render_passed() -> None:
    """通过时渲染出「验证通过」与所跑命令。"""
    result = VerifyResult(status="ok", command="pytest -q", exit_code=0, summary="2 passed")
    text = result.render()
    assert "验证通过" in text
    assert "pytest -q" in text


def test_render_failed_lists_issues() -> None:
    """失败时列出问题位置，方便模型直接定位。"""
    result = VerifyResult(status="failed", command="pytest -q", exit_code=1)
    result.issues = parse_issues(PYTEST_FAILURE)
    text = result.render()
    assert "发现" in text
    assert "tests/test_math.py:5" in text


def test_render_not_configured() -> None:
    """没检测到测试命令时明确写「未检测到」，与通过区分开。"""
    assert "未检测到" in VerifyResult(status="not_configured").render()


def test_ok_property_covers_non_failures() -> None:
    """`ok` 把 skipped/not_configured 视为「非失败」，但仍不是 ran。"""
    assert VerifyResult(status="ok").ok
    assert VerifyResult(status="skipped").ok
    assert VerifyResult(status="not_configured").ok
    assert not VerifyResult(status="failed").ok


def test_ran_property() -> None:
    """只有真正执行过的 ok/failed 才算 ran。"""
    assert VerifyResult(status="ok").ran
    assert VerifyResult(status="failed").ran
    assert not VerifyResult(status="skipped").ran
    assert not VerifyResult(status="not_configured").ran


# ---------------- 命令探测（不依赖沙箱的分支） ----------------

def test_override_wins() -> None:
    """显式给定测试命令时直接采用，不去探测沙箱。"""
    class _UnusedSandbox:
        """有 override 时不应被探测的沙箱桩。"""
        def run(self, *args, **kwargs):  # pragma: no cover - 不该被调用
            """一旦被调用就断言失败。"""
            raise AssertionError("有 override 时不该去探测")

    assert detect_test_command(_UnusedSandbox(), "/x", override="make check") == "make check"


def test_run_tests_without_a_command_is_skipped_not_success() -> None:
    """模型主动跑测试但项目没有测试命令：事件不能记成「成功」。"""
    class _NoTestsSandbox:
        """不提供测试命令的沙箱桩。"""
        settings = Settings(_env_file=None, wsl_workspace="/ws")

        def run(  # noqa: ANN001
            self, command, *, cwd=None, timeout=None, capture_limit=None
        ):
            """返回空输出的成功执行结果。"""
            return ExecResult(
                command=command, exit_code=0, stdout="", stderr="", duration_ms=1
            )

        def cached_probe(self, key, producer):  # noqa: ANN001
            """直接调用 producer，不缓存。"""
            return producer()

        def forget_probe(self, key):  # noqa: ANN001
            """空操作，无缓存可清。"""
            return None

    sandbox = _NoTestsSandbox()
    tool = build_test_tool(sandbox.settings, sandbox)  # type: ignore[arg-type]

    _text, artifact = unpack(tool.invoke({"reason": "跑测试"}))

    assert artifact is not None
    assert artifact["skipped"] is True
    assert artifact["ok"] is False


# ---------------- 无测试项目的降级验证 ----------------
#
# 识别不出测试命令时原先是 `not_configured` → 路由判为非 failed → 审计记
# `ok=True`，「没验证」与「验证通过」在账上长得一样（IMPROVEMENT_PLAN 的 P0-2）。
# P0-3 的修复又放大了它：make/npm 派生的命令不再走自动 verify。

class _ProbeSandbox:
    """把探测脚本的输出换成固定内容；`run` 记录被调用次数。"""

    def __init__(self, lines: str) -> None:
        """保存探测输出并初始化运行计数与缓存。"""
        self.lines = lines
        self.runs = 0
        self._cache: dict[str, object] = {}

    def run(self, command: str, *, cwd=None, timeout=None, capture_limit=None):
        """计数并返回预设 stdout 的成功结果。"""
        from ubismart.sandbox.wsl_exec import ExecResult

        self.runs += 1
        return ExecResult(
            command=command, exit_code=0, stdout=self.lines, stderr="", duration_ms=1
        )

    def cached_probe(self, key, producer):
        """按 key 缓存 producer 结果。"""
        if key not in self._cache:
            self._cache[key] = producer()
        return self._cache[key]

    def forget_probe(self, key):
        """移除指定 key 的缓存。"""
        self._cache.pop(key, None)


def test_a_python_project_without_tests_falls_back_to_a_syntax_check() -> None:
    """有 Python 但没测试命令时退化到语法检查，而不是判为无验证。"""
    from ubismart.tools.testrun import _SYNTAX_CHECK, detect_test_command

    sandbox = _ProbeSandbox("HAS python\n")
    assert detect_test_command(sandbox, "/ws", allow_manifest=False) == _SYNTAX_CHECK


def test_syntax_fallback_uses_an_isolated_interpreter() -> None:
    """语法兜底以 stdin 执行，必须 -I 隔离 cwd，避免导入工作区 ast.py。"""
    from ubismart.tools.testrun import _SYNTAX_CHECK

    assert _SYNTAX_CHECK.startswith("python3 -I - <<'__AGENT_SYNTAX__'")


def test_project_venv_python_is_used_for_pytest() -> None:
    """项目自带 .venv 时优先用它跑 pytest，保证依赖与项目一致。"""
    from ubismart.tools.testrun import detect_test_command

    sandbox = _ProbeSandbox(
        "DIR tests\nHAS pytest\nPY .venv/bin/python\n"
    )
    assert (
        detect_test_command(sandbox, "/ws", allow_manifest=False)
        == ".venv/bin/python -m pytest -q"
    )


def test_project_pytest_command_can_rerun_selected_tests() -> None:
    """在已有 pytest 命令后追加选中的测试节点。"""
    from ubismart.tools.testrun import _selected_command

    assert (
        _selected_command(
            ".venv/bin/python -m pytest -q", ("tests/test_x.py::test_a",)
        )
        == ".venv/bin/python -m pytest -q tests/test_x.py::test_a"
    )


def test_a_project_without_any_source_stays_not_configured() -> None:
    """没有源码就没有可做的校验 —— 这时如实返回空串（`not_configured`）。"""
    from ubismart.tools.testrun import detect_test_command

    sandbox = _ProbeSandbox("DIR tests\n")  # 有 tests 目录但没源码
    assert detect_test_command(sandbox, "/ws", allow_manifest=False) == ""


def test_the_syntax_fallback_is_not_cached() -> None:
    """兜底是这里最弱的一档，不能记死。

    任务常常是先建目录、后写测试 —— 把降级结果缓存下来，真正的测试命令就再也
    发现不了（这与"不缓存没探到"是同一条理由）。
    """
    from ubismart.tools.testrun import detect_test_command

    sandbox = _ProbeSandbox("HAS python\n")
    detect_test_command(sandbox, "/ws", allow_manifest=False)  # 探一次，不留下缓存
    sandbox.lines = "HAS python\nDIR tests\nHAS pytest\n"  # 项目补上了测试

    assert detect_test_command(sandbox, "/ws", allow_manifest=False) == "python3 -m pytest -q"


def test_the_audit_records_not_configured_as_unverified_not_passed() -> None:
    """审计里的 `ok` 必须是三态：通过 / 失败 / **没验证**。

    把"没做"记成"通过"会让验证缺口在账上看不出来 —— 而审计本该是可信来源。
    """
    from ubismart.runtime import _verification_verdict

    assert _verification_verdict({"status": "ok"}) is True
    assert _verification_verdict({"status": "failed"}) is False
    assert _verification_verdict({"status": "not_configured"}) is None
    assert _verification_verdict({"status": "skipped"}) is None
    assert _verification_verdict({}) is None


def test_selected_command_appends_a_safe_pytest_nodeid() -> None:
    """合法节点 id 可安全追加到 pytest 命令后。"""
    assert (
        _selected_command("pytest", ("tests/test_x.py::test_y",))
        == "pytest tests/test_x.py::test_y"
    )


def test_selected_command_refuses_shell_like_selectors() -> None:
    """选项式或非 pytest 命令的选择器被拒（返回空），防止注入。"""
    assert _selected_command("pytest", ("-k foo",)) == ""
    assert _selected_command("make test", ("tests/test_x.py",)) == ""
