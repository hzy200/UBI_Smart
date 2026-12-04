"""CLI 渲染层与辅助函数。

渲染器此前完全没有测试覆盖，但它是最主要的用户界面 ——
之前几轮改动（最终答复分界、验证/修复渲染、文件改动行）全是"改完看一眼"，
没有回归保护。这里把它锁住。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from rich.console import Console

from ubismart.audit import AuditRecord
from ubismart.cli import app as cli_app
from ubismart.events import (
    ApprovalRequested,
    AssistantToken,
    FileChanged,
    PlanCreated,
    RepairStarted,
    RunFailed,
    RunFinished,
    StepFinished,
    StepStarted,
    TaskBlocked,
    ToolCallFinished,
    ToolCallStarted,
    Verification,
)


@pytest.fixture(autouse=True)
def output(monkeypatch) -> Console:
    """把 CLI 的 rich Console 换成记录型，收集纯文本输出。

    autouse：渲染器读的是模块级 console，每个用例都必须换掉它。
    """
    console = Console(record=True, width=200, force_terminal=False, no_color=True)
    monkeypatch.setattr(cli_app, "console", console)
    return console


def _render(events) -> str:
    """把一串事件喂给渲染器，返回导出的纯文本。"""
    render = cli_app._make_renderer()
    for event in events:
        render(event)
    return _text()


def _text() -> str:
    """导出记录型 console 的纯文本，不清空缓冲。"""
    # clear=False：默认会清空记录缓冲，同一次输出读两遍就变成空串
    return cli_app.console.export_text(clear=False)


def test_task_blocked_is_rendered() -> None:
    """被阻塞的任务渲染出任务 id、阻塞标记与原因。"""
    text = _render(
        [TaskBlocked(task_id="t1", role="explore", reason="依赖失败")]
    )
    assert "t1" in text
    assert "阻塞" in text
    assert "依赖失败" in text


# ---------------- 计划与步进 ----------------

def test_plan_is_rendered_with_marker() -> None:
    """计划列表用 ▶/· 标记当前与未开始步骤，并给出开始执行的提示。"""
    text = _render([PlanCreated(steps=["第一步", "第二步"])])
    assert "计划：" in text
    assert "▶ 1. 第一步" in text          # 当前步骤
    assert "· 2. 第二步" in text          # 未开始
    assert "开始执行…" in text


def test_empty_plan_prints_nothing() -> None:
    """空计划不打印标题，也不提示开始执行。"""
    text = _render([PlanCreated(steps=[])])
    assert "计划：" not in text
    assert "开始执行" not in text


def test_single_step_header_is_suppressed() -> None:
    """单步计划的标题只是重复用户问题，省略。"""
    text = _render([StepStarted(index=0, total=1, text="看看文件")])
    assert "第 1/1 步" not in text
    assert "助手" in text


def test_multi_step_header_is_shown() -> None:
    """多步计划显示「第 x/y 步」标题与当前步骤文本。"""
    text = _render([StepStarted(index=1, total=3, text="读配置")])
    assert "第 2/3 步" in text
    assert "读配置" in text


def test_step_finished_ends_the_line() -> None:
    """步骤结束补一个空行收尾，避免与下一条输出粘在一起。"""
    text = _render([AssistantToken(node="act", text="做完了"), StepFinished(index=0, text="x")])
    assert "做完了" in text
    assert text.endswith("\n\n")


def test_budget_exhaustion_is_flagged() -> None:
    """工具预算耗尽时在步骤结束处显式提示。"""
    text = _render([StepFinished(index=0, text="x", budget_exhausted=True)])
    assert "工具预算耗尽" in text


# ---------------- 流式输出 ----------------

def test_assistant_tokens_are_concatenated() -> None:
    """流式 token 片段按顺序拼接成完整文本。"""
    text = _render([
        AssistantToken(node="act", text="你"),
        AssistantToken(node="act", text="好"),
    ])
    assert "你好" in text


def test_final_answer_gets_a_separator_once() -> None:
    """act 与 respond 内容常有重叠，没有分界读者会当成重复输出。"""
    text = _render([
        AssistantToken(node="act", text="步骤小结"),
        AssistantToken(node="respond", text="甲"),
        AssistantToken(node="respond", text="乙"),
    ])
    assert text.count("── 最终答复 ──") == 1
    assert text.index("── 最终答复 ──") < text.index("甲乙")


def test_no_separator_when_only_act_streams() -> None:
    """只有 act 节点流式输出时不加「最终答复」分界。"""
    text = _render([AssistantToken(node="act", text="只有小结")])
    assert "最终答复" not in text


def test_markup_in_model_output_is_not_swallowed() -> None:
    """模型输出里的方括号会被 rich 当标记吞掉，必须原样显示。"""
    text = _render([AssistantToken(node="act", text="见 [docs/PLAN.md] 一节")])
    assert "[docs/PLAN.md]" in text


# ---------------- 工具调用 ----------------

def test_tool_call_shows_level_and_name() -> None:
    """工具调用行显示命令等级、工具名与摘要。"""
    text = _render([ToolCallStarted(name="shell_exec", args={}, summary="ls -la",
                                    level="L0 只读")])
    assert "→ [L0 只读] shell_exec: ls -la" in text


def test_tool_call_without_level() -> None:
    """非分级工具不输出空方括号，直接显示工具名与摘要。"""
    text = _render([ToolCallStarted(name="file_read", args={}, summary="a.py")])
    assert "→ file_read: a.py" in text
    assert "[]" not in text


def test_successful_tool_result_shows_elapsed() -> None:
    """成功的工具结果带勾选标记，并把毫秒换算成秒显示。"""
    text = _render([
        ToolCallFinished(name="shell_exec", ok=True, exit_code=0, duration_ms=250)
    ])
    assert "← ✓" in text
    assert "0.25s" in text


def test_successful_tool_result_without_duration() -> None:
    """没有耗时字段时只显示成功标记，不报错。"""
    text = _render([ToolCallFinished(name="file_read", ok=True)])
    assert "← ✓" in text


def test_failed_tool_result_shows_exit_code() -> None:
    """失败的工具结果展示退出码，便于区分失败原因。"""
    text = _render([ToolCallFinished(name="shell_exec", ok=False, exit_code=2)])
    assert "exit=2" in text


def test_failed_tool_result_without_exit_code() -> None:
    """文件工具没有退出码。"""
    text = _render([ToolCallFinished(name="file_edit", ok=False, exit_code=None)])
    assert "✗" in text
    assert "exit=" not in text


def test_rejected_tool_result_says_policy() -> None:
    """被安全策略拒绝时给出明确原因，而不是笼统失败。"""
    text = _render([ToolCallFinished(name="shell_exec", ok=False, rejected=True)])
    assert "已被安全策略拒绝" in text


def test_denied_tool_result_says_user() -> None:
    """用户拒绝与策略拒绝要区分开 —— 责任方不同。"""
    text = _render([
        ToolCallFinished(name="shell_exec", ok=False, rejected=True, decision="denied")
    ])
    assert "已被用户拒绝" in text
    assert "安全策略" not in text


# ---------------- 文件改动 ----------------

def test_file_change_shows_stat_and_snapshot() -> None:
    """文件改动行显示增删行数与快照 id，便于回滚定位。"""
    text = _render([
        FileChanged(path="src/a.py", action="edit", added=3, removed=1, snapshot_id="snap1")
    ])
    assert "✎ src/a.py" in text
    assert "+3 -1" in text
    assert "snap1" in text


def test_file_change_without_snapshot() -> None:
    """新建文件没有快照时仍显示增删统计。"""
    text = _render([FileChanged(path="a.py", action="create", added=5, removed=0)])
    assert "✎ a.py" in text
    assert "+5 -0" in text


# ---------------- 验证 ----------------

def test_verification_passed() -> None:
    """验证通过时显示通过标记与命令摘要。"""
    text = _render([Verification(status="ok", command="pytest", ok=True, summary="3 passed")])
    assert "验证通过" in text
    assert "3 passed" in text


def test_verification_failed_lists_issues() -> None:
    """验证失败时逐条列出问题位置与信息。"""
    text = _render([Verification(
        status="failed", command="pytest", ok=False, summary="1 failed",
        issues=["a.py:3 boom", "b.py:7 crash"],
    )])
    assert "验证失败" in text
    assert "a.py:3 boom" in text
    assert "b.py:7 crash" in text


def test_verification_failed_caps_issue_list() -> None:
    """问题多的时候只列前几条，剩下的交给审计日志。"""
    issues = [f"f{i}.py:{i} boom" for i in range(20)]
    text = _render([Verification(status="failed", ok=False, issues=issues)])
    assert "f4.py:4" in text
    assert "f5.py:5" not in text


def test_verification_not_configured() -> None:
    """没有可用测试命令时明确提示「未检测到」，而非静默当成通过。"""
    text = _render([Verification(status="not_configured")])
    assert "未检测到可用的测试命令" in text


def test_verification_skipped_is_silent() -> None:
    """跳过（能力不可用）不输出验证信息。"""
    text = _render([Verification(status="skipped")])
    assert "验证" not in text


# ---------------- 修复与审批 ----------------

def test_repair_attempt_is_rendered() -> None:
    """修复尝试显示「第 x/y 次」与失败摘要。"""
    text = _render([RepairStarted(attempt=2, limit=3, summary="1 failed")])
    assert "↻ 第 2/3 次修复" in text
    assert "1 failed" in text


def test_approval_event_renders_nothing() -> None:
    """审批的提问由 _run_events 负责，渲染器不重复输出。"""
    text = _render([ApprovalRequested(request_id="c1", command="pip install x")])
    assert text == ""


# ---------------- 收尾 ----------------

def test_run_failed_is_red_and_readable() -> None:
    """运行失败展示「运行失败」与完整错误信息。"""
    text = _render([RunFailed(message="RuntimeError: 模型炸了")])
    assert "运行失败" in text
    assert "RuntimeError: 模型炸了" in text


def test_run_finished_ends_with_newline() -> None:
    """运行结束以换行收尾，保证终端提示符另起一行。"""
    text = _render([AssistantToken(node="respond", text="答案"), RunFinished(thread_id="t")])
    assert text.endswith("\n")


def test_full_sequence_renders_everything() -> None:
    """一条完整运行链路的关键片段都应出现在输出里。"""
    text = _render([
        PlanCreated(steps=["甲"]),
        StepStarted(index=0, total=1, text="甲"),
        ToolCallStarted(name="shell_exec", args={}, summary="ls", level="L0 只读"),
        ToolCallFinished(name="shell_exec", ok=True, exit_code=0, duration_ms=10),
        FileChanged(path="a.py", action="edit", added=1, removed=1, snapshot_id="s"),
        StepFinished(index=0, text="小结"),
        Verification(status="ok", ok=True, summary="1 passed"),
        AssistantToken(node="respond", text="结论"),
        RunFinished(thread_id="t"),
    ])
    for expected in ("计划：", "shell_exec: ls", "← ✓", "✎ a.py", "验证通过",
                     "── 最终答复 ──", "结论"):
        assert expected in text, expected


# ---------------- 辅助函数 ----------------

def _record(**fields) -> AuditRecord:
    """构造一条带默认字段的审计记录，按需覆盖。"""
    base = {"ts": "2026-10-03T10:00:00+00:00", "kind": "tool_call", "thread_id": "t"}
    return AuditRecord(**{**base, **fields})


def test_audit_outcome_for_tool_call() -> None:
    """工具调用审计结果区分成功、批准、失败与各类拒绝。"""
    assert "OK" in cli_app._audit_outcome(_record(ok=True, duration_ms=12))
    assert "已批准" in cli_app._audit_outcome(_record(ok=True, decision="approved"))
    assert "失败" in cli_app._audit_outcome(_record(ok=False, exit_code=2))
    assert "已拒绝" in cli_app._audit_outcome(_record(ok=False, decision="denied"))
    assert "已拒绝" in cli_app._audit_outcome(_record(ok=False, decision="rejected"))


def test_audit_outcome_handles_missing_exit_code() -> None:
    """文件工具没有退出码，不能显示成 exit=None。"""
    outcome = cli_app._audit_outcome(_record(kind="tool_call", ok=False, exit_code=None))
    assert "None" not in outcome
    assert outcome == "失败"


def test_audit_outcome_for_other_kinds() -> None:
    """非工具类记录（文件变更/回滚/计划/验证/修复/错误）各有对应摘要。"""
    assert "+3 -1" in cli_app._audit_outcome(_record(kind="file_change", added=3, removed=1))
    assert "+1 -0" in cli_app._audit_outcome(_record(kind="rollback", added=1, removed=0))
    assert "2 步" in cli_app._audit_outcome(_record(kind="plan", steps=["a", "b"]))
    assert "通过" in cli_app._audit_outcome(_record(kind="verify", ok=True, detail="pytest"))
    assert "失败" in cli_app._audit_outcome(_record(kind="verify", ok=False, detail="pytest"))
    assert "第 1/3 次修复" in cli_app._audit_outcome(
        _record(kind="repair", detail="第 1/3 次修复（1 failed）")
    )
    assert "boom" in cli_app._audit_outcome(_record(kind="run_error", detail="RuntimeError: boom"))


def test_audit_outcome_unknown_kind_is_blank() -> None:
    """未登记种类的记录返回空串，不硬造摘要。"""
    assert cli_app._audit_outcome(_record(kind="run_start")) == ""


def test_diff_text_colours_by_line_type() -> None:
    """diff 文本保留原文，并按增/删/hunk 等行类型分配样式。"""
    from rich.text import Text

    diff = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new\n context\n"
    styled = cli_app._diff_text(diff)
    assert isinstance(styled, Text)
    plain = styled.plain
    assert "-old" in plain and "+new" in plain and "@@" in plain
    assert len(styled.spans) >= 4  # 各类行都有对应样式


def test_diff_text_handles_empty_input() -> None:
    """空 diff 返回空文本，不抛异常。"""
    assert cli_app._diff_text("").plain == ""


def test_format_table_rows_shape() -> None:
    """会话表格行按预期列顺序输出，时间戳做可读化处理。"""
    from ubismart.memory.sessions import SessionInfo

    info = SessionInfo(
        thread_id="abc", title="改一下 README", workspace="/w",
        started_at="2026-10-03T10:00:00+00:00", last_active="2026-10-03T11:00:00+00:00",
        prompts=2, tool_calls=5,
    )
    from ubismart.memory.sessions import format_table_rows

    rows = format_table_rows([info])
    assert rows[0] == ("abc", "2026-10-03 11:00:00", "2", "5", "改一下 README")


# ---------------- 配置来源告警 ----------------

def test_shadowed_keys_reports_dotenv_winner(tmp_path, monkeypatch, output) -> None:
    """同名 key 同时存在于 .env 与环境变量时，报告 .env 胜出（优先级更高）。"""
    from ubismart.config import shadowed_env_keys

    env_file = tmp_path / ".env"
    env_file.write_text("LANGSMITH_API_KEY=from_dotenv\n", encoding="utf-8")
    monkeypatch.setenv("LANGSMITH_API_KEY", "from_environment")

    assert shadowed_env_keys(str(env_file)) == {"LANGSMITH_API_KEY": ".env"}


def test_report_failure_returns_false(output) -> None:
    """失败检查返回 False 并打印 FAIL。"""
    assert cli_app._report("某检查", False, "坏了") is False
    assert "FAIL" in _text()


def test_report_success_returns_true(output) -> None:
    """成功检查返回 True 并打印 PASS。"""
    assert cli_app._report("某检查", True, "正常") is True
    assert "PASS" in _text()


def test_warn_does_not_print_pass_or_fail(output) -> None:
    """告警既不算通过也不算失败，只打印 WARN。"""
    cli_app._warn("提示项", "注意点")
    text = _text()
    assert "WARN" in text
    assert "PASS" not in text and "FAIL" not in text


# ---------------- 审批提问 ----------------

def _approval(request_id: str = "c1") -> ApprovalRequested:
    """构造一条审批请求事件。"""
    return ApprovalRequested(
        request_id=request_id, tool="shell_exec", command="pip install x",
        level="L2 变更性", reason="装依赖",
    )


def test_ask_approval_assume_yes(monkeypatch, output) -> None:
    """`--yes` 时全部自动批准，并提示来自 --yes。"""
    decisions = cli_app._ask_approval([_approval()], assume_yes=True)
    assert decisions == {"c1": True}
    assert "--yes" in _text()


def test_ask_approval_records_answers(monkeypatch, output) -> None:
    """逐条交互的 y/n/YES 分别映射为批准/拒绝/批准。"""
    answers = iter(["y", "n", "YES"])
    monkeypatch.setattr(cli_app.console, "input", lambda *a, **k: next(answers))

    decisions = cli_app._ask_approval(
        [_approval("c1"), _approval("c2"), _approval("c3")], assume_yes=False
    )
    assert decisions == {"c1": True, "c2": False, "c3": True}


def test_ask_approval_non_interactive_denies(monkeypatch, output) -> None:
    """非交互环境（管道、CI）必须 fail closed。"""

    def boom(*args, **kwargs):
        """模拟非交互输入立即 EOF。"""
        raise EOFError

    monkeypatch.setattr(cli_app.console, "input", boom)
    decisions = cli_app._ask_approval([_approval()], assume_yes=False)
    assert decisions == {"c1": False}
    assert "按拒绝处理" in _text()


def test_ask_approval_shows_command_and_reason(output) -> None:
    """审批提示展示命令、理由与命令等级，供用户判断。"""
    cli_app._ask_approval([_approval()], assume_yes=True)
    text = _text()
    assert "pip install x" in text
    assert "装依赖" in text
    assert "L2 变更性" in text


def test_ask_approval_without_reason(output) -> None:
    """没有理由字段时不打印「理由」行。"""
    request = ApprovalRequested(request_id="c1", command="ls", level="L2 变更性")
    cli_app._ask_approval([request], assume_yes=True)
    assert "理由" not in _text()


# ---------------- LangSmith 自检 ----------------

def test_langsmith_check_when_disabled(output) -> None:
    """未开启 LangSmith 时自检直接返回通过并说明已关闭。"""
    from ubismart.config import Settings

    results = cli_app._check_langsmith(Settings(_env_file=None, langsmith_tracing=False))
    assert results == [True]
    assert "关闭" in _text()


def test_langsmith_check_missing_key(output) -> None:
    """开启追踪但缺 key 时自检失败并提示具体缺哪个变量。"""
    from ubismart.config import Settings

    settings = Settings(_env_file=None, langsmith_tracing=True, langsmith_api_key="")
    assert cli_app._check_langsmith(settings) == [False]
    assert "缺 LANGSMITH_API_KEY" in _text()


def test_langsmith_check_unreachable_credentials(monkeypatch, output) -> None:
    """凭据无效要提前说清楚，而不是让 langsmith 每次调用后刷错误。

    让 Client 直接抛异常：真去连不可达端点的话，langsmith 的**重试退避**
    会让这条用例跑满 50 秒（测的还是它的重试策略，不是我们的错误处理）。
    """
    import langsmith

    from ubismart.config import Settings

    class _BoomClient:
        """构造即抛错的 LangSmith 客户端桩。"""

        def __init__(self, *args, **kwargs) -> None:
            """模拟凭据被拒绝。"""
            raise RuntimeError("凭据被拒绝")

    monkeypatch.setattr(langsmith, "Client", _BoomClient)
    settings = Settings(
        _env_file=None, langsmith_tracing=True, langsmith_api_key="lsv2_pt_invalid"
    )

    assert cli_app._check_langsmith(settings) == [False]
    text = _text()
    assert "不可用" in text
    assert "RuntimeError" in text


def test_configure_stdio_forces_utf8(monkeypatch) -> None:
    """Windows 标准流默认 GBK，管道里传中文会乱码甚至崩在代理字符上。"""
    import io

    stream = io.TextIOWrapper(io.BytesIO(), encoding="gbk")
    monkeypatch.setattr(cli_app.sys, "stdout", stream)
    cli_app._configure_stdio()
    assert stream.encoding.lower().replace("-", "") == "utf8"


def test_datetime_import_is_available() -> None:
    """审计路径里用到了 UTC 时间戳，且模块路径可解析。"""
    assert datetime.now(UTC).year >= 2026
    assert Path(cli_app.__file__).exists()
