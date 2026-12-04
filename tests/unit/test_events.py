"""领域事件与审计契约：事件可序列化/不可变、runtime 翻译与审计三态。

覆盖 `events.py` 的事件模型约束（可 JSON 化、冻结、type 判别），
`AgentRuntime` 把工具/文件产物翻译成事件的规则，以及中断、验证等
三态语义在事件与审计两侧如何保持一致。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage
from pydantic import ValidationError

from ubismart.audit import AuditLogger, AuditRecord, read_records
from ubismart.audit.logger import now_iso
from ubismart.config import Settings
from ubismart.events import (
    FileChanged,
    PlanCreated,
    RunFailed,
    RunFinished,
    RunStarted,
    StepFinished,
    StepStarted,
    ToolCallFinished,
    ToolCallStarted,
)
from ubismart.runtime import AgentRuntime
from ubismart.runtime.event_map import EventMapMixin
from ubismart.session.tool_journal import unknown_result_artifact
from ubismart.tools.artifacts import (
    CallArtifact,
    FileArtifact,
    ReportArtifact,
    ShellArtifact,
    pack,
    unpack,
)


def _runtime() -> AgentRuntime:
    """构造固定 workspace 的 runtime，避免构造时探测 WSL。"""
    # 显式给 workspace，避免构造时去探测 WSL
    return AgentRuntime(Settings(_env_file=None), workspace="/tmp/ws")


# ---------------- 事件模型 ----------------

def test_events_are_json_serializable_for_sse() -> None:
    """所有事件 model_dump 后都能 json 序列化，且 type 字段与模型自带值一致。"""
    for event in (
        PlanCreated(steps=["a"]),
        StepStarted(index=0, total=2, text="a"),
        StepFinished(index=0, text="done", budget_exhausted=True),
        ToolCallStarted(name="shell_exec", args={"command": "ls"}, level="L0 只读"),
        ToolCallFinished(name="shell_exec", ok=True, exit_code=0),
        RunStarted(thread_id="t"),
        RunFinished(thread_id="t", answer="ok"),
        RunFailed(message="boom"),
    ):
        payload = json.dumps(event.model_dump(), ensure_ascii=False)
        assert json.loads(payload)["type"] == event.type


def test_event_type_discriminator() -> None:
    """每种事件自带固定 type，可作为判别字段区分事件类型。"""
    assert PlanCreated().type == "plan_created"
    assert RunStarted().type == "run_started"
    assert RunFinished().type == "run_finished"


def test_events_are_frozen() -> None:
    """事件不可变：前端拿到手的事件不应被别的 handler 改写。"""
    event = RunFinished(thread_id="t")
    with pytest.raises(ValidationError):
        event.thread_id = "other"  # type: ignore[misc]


# ---------------- runtime 翻译 ----------------

def test_tool_started_classifies_shell_command() -> None:
    """shell 命令按风险分级着色，summary 取 command 字段。"""
    event = _runtime()._tool_started("shell_exec", {"command": "ls -la", "reason": "r"})
    assert isinstance(event, ToolCallStarted)
    assert event.level == "L0 只读"
    assert event.summary == "ls -la"


def test_tool_started_flags_dangerous_command_for_ui() -> None:
    """着色归着色：等级只用于前端展示，不放行任何东西。"""
    event = _runtime()._tool_started("shell_exec", {"command": "rm -rf /"})
    assert event.level == "L3 危险"


def test_tool_started_without_level_for_non_shell_tools() -> None:
    """非 shell 工具不参与命令分级，level 为 None，summary 取 path。"""
    event = _runtime()._tool_started("file_read", {"path": "a.py"})
    assert event.level is None
    assert event.summary == "a.py"


def test_tool_finished_reads_shell_artifact() -> None:
    """从 ShellArtifact 读取成功/退出码/耗时/等级，且不误标为拒绝。"""
    artifact = ShellArtifact(
        command="echo hi", ok=True, exit_code=0, duration_ms=42, level=0, level_label="L0 只读"
    )
    message = ToolMessage(
        content="[L0 只读] r\nexit_code=0", tool_call_id="1", name="shell_exec",
        artifact=artifact.model_dump(),
    )
    event = _runtime()._tool_finished(message)
    assert isinstance(event, ToolCallFinished)
    assert event.ok is True
    assert event.exit_code == 0
    assert event.duration_ms == 42
    assert event.level == "L0 只读"
    assert event.rejected is False


def test_tool_finished_marks_rejection() -> None:
    """被安全策略拦截的 shell 调用标记 rejected，且没有退出码。"""
    artifact = ShellArtifact(ok=False, rejected=True, level=3, level_label="L3 危险")
    message = ToolMessage(
        content="命令被安全策略拒绝。", tool_call_id="1", name="shell_exec",
        artifact=artifact.model_dump(),
    )
    event = _runtime()._tool_finished(message)
    assert event.rejected is True
    assert event.exit_code is None


def test_tool_finished_without_artifact_falls_back_to_text() -> None:
    """无 artifact 时按文本前缀粗判成败：正常输出成功，异常前缀失败。"""
    ok = _runtime()._tool_finished(ToolMessage(content="正常输出", tool_call_id="1", name="t"))
    assert ok.ok is True

    bad = _runtime()._tool_finished(
        ToolMessage(content="工具执行异常：RuntimeError: x", tool_call_id="1", name="t")
    )
    assert bad.ok is False


def test_interrupted_result_is_not_reported_as_success() -> None:
    """结果未知既不是成功也不是普通失败，事件与审计都必须保留三态。"""
    artifact = unknown_result_artifact("shell_exec")
    message = ToolMessage(
        content=pack("上一次执行在工具返回前中断，结果未知。", artifact),
        tool_call_id="c1",
        name="shell_exec",
        artifact=artifact,
    )
    event = _runtime()._tool_finished(message)

    assert event.ok is False
    assert event.interrupted is True
    assert event.rejected is False


def test_interrupted_tool_audit_is_recorded_as_unknown(tmp_path) -> None:
    """中断（结果未知）的工具调用在审计里 ok 记 None，而非成功或失败。"""
    runtime = AgentRuntime(
        Settings(_env_file=None),
        workspace="/tmp/ws",
        audit=AuditLogger(tmp_path),
    )
    artifact = unknown_result_artifact("shell_exec")
    message = ToolMessage(
        content=pack("结果未知", artifact),
        tool_call_id="c1",
        name="shell_exec",
        artifact=artifact,
    )
    event = runtime._tool_finished(message)
    runtime._audit_tool_call(None, event, "t")

    record = next(r for r in read_records(runtime.audit_path) if r.kind == "tool_call")
    assert record.ok is None
    assert record.tool == "shell_exec"


def test_tool_finished_preview_is_truncated() -> None:
    """超长输出只保留前缀并加省略号，避免 SSE 单帧过大。"""
    message = ToolMessage(content="x" * 5000, tool_call_id="1", name="t")
    event = _runtime()._tool_finished(message)
    assert len(event.preview) <= 241
    assert event.preview.endswith("…")


def test_tool_finished_survives_malformed_artifact() -> None:
    """artifact 结构非法时不抛异常，仍能构造出完成事件。"""
    message = ToolMessage(content="out", tool_call_id="1", name="t", artifact={"ok": "not-a-bool"})
    event = _runtime()._tool_finished(message)
    assert event.name == "t"


# ---------------- workspace 解析 ----------------

def _file_message(**artifact_fields) -> ToolMessage:
    """用给定文件产物字段构造 file_edit 工具消息。"""
    artifact = FileArtifact(**artifact_fields).model_dump()
    return ToolMessage(content="…", tool_call_id="1", name="file_edit", artifact=artifact)


def test_file_changed_emitted_for_mutating_actions() -> None:
    """create/overwrite/edit 等变更动作发出 FileChanged，带增删行与快照 id。"""
    for action in ("create", "overwrite", "edit"):
        event = AgentRuntime._file_changed(
            _file_message(path="a.py", action=action, ok=True, added=3, removed=1,
                          diff="--- a\n+++ b\n", snapshot_id="snap1")
        )
        assert event is not None, action
        assert event.path == "a.py"
        assert event.added == 3
        assert event.removed == 1
        assert event.snapshot_id == "snap1"


def test_report_artifact_emits_file_changed() -> None:
    """报告导出产物同样按文件变更发出事件。"""
    artifact = ReportArtifact(
        path="reports/report.md",
        action="create",
        ok=True,
        added=128,
        snapshot_id="snap-report",
    ).model_dump()
    event = AgentRuntime._file_changed(
        ToolMessage(
            content="…",
            tool_call_id="1",
            name="report_export",
            artifact=artifact,
        )
    )
    assert event is not None
    assert event.path == "reports/report.md"
    assert event.action == "create"
    assert event.snapshot_id == "snap-report"


def test_file_changed_not_emitted_for_read() -> None:
    """只读动作不产生文件变更事件。"""
    assert AgentRuntime._file_changed(_file_message(path="a.py", action="read", ok=True)) is None


def test_file_changed_not_emitted_when_rejected_or_failed() -> None:
    """被拒或执行失败的动作都不算文件变更。"""
    assert AgentRuntime._file_changed(
        _file_message(path="a.py", action="edit", ok=False, rejected=True)
    ) is None
    assert AgentRuntime._file_changed(
        _file_message(path="a.py", action="edit", ok=False)
    ) is None


def test_batch_edit_emits_one_file_changed_per_file() -> None:
    """批量编辑为每个文件各发一个 FileChanged，保留各自快照 id 与顺序。"""
    artifact = CallArtifact(
        tool="file_edit_many",
        ok=True,
        files=["a.py", "b.py"],
        file_changes=[
            {"path": "a.py", "action": "edit", "added": 2, "removed": 1,
             "diff": "--- a/a.py\n+++ b/a.py\n", "snapshot_id": "s1"},
            {"path": "b.py", "action": "edit", "added": 1, "removed": 1,
             "diff": "--- a/b.py\n+++ b/b.py\n", "snapshot_id": "s2"},
        ],
    )
    message = ToolMessage(
        content="batch",
        tool_call_id="1",
        name="file_edit_many",
        artifact=artifact.model_dump(),
    )

    changes = _runtime()._file_changes(message)

    assert [item.path for item in changes] == ["a.py", "b.py"]
    assert [item.snapshot_id for item in changes] == ["s1", "s2"]
    assert all(item.action == "edit" for item in changes)


def test_file_changed_ignores_shell_artifact() -> None:
    """非文件产物（如 shell）不产生文件变更事件。"""
    message = ToolMessage(
        content="x",
        tool_call_id="1",
        name="shell_exec",
        artifact=ShellArtifact(command="ls", ok=True).model_dump(),
    )
    assert AgentRuntime._file_changed(message) is None


def test_tool_finished_maps_file_artifact() -> None:
    """文件工具的完成事件等级记为「文件工具」，且没有退出码。"""
    event = _runtime()._tool_finished(
        _file_message(path="a.py", action="edit", ok=True, added=1, removed=1)
    )
    assert isinstance(event, ToolCallFinished)
    assert event.ok is True
    assert event.level == "文件工具"
    assert event.exit_code is None


def test_tool_finished_marks_rejected_file_operation() -> None:
    """被拒的文件操作在完成事件里标记 rejected。"""
    event = _runtime()._tool_finished(_file_message(path="a.py", action="edit", rejected=True))
    assert event.rejected is True


# ---------------- 审计记录 ----------------

def _audited_runtime(tmp_path) -> AgentRuntime:
    """构造挂载临时审计目录的 runtime。"""
    return AgentRuntime(
        Settings(_env_file=None), workspace="/tmp/ws", audit=AuditLogger(tmp_path)
    )


def test_audit_records_rejected_tool_call(tmp_path) -> None:
    """被拒的工具调用落审计：decision=rejected、等级、参数与 ok=False。"""
    runtime = _audited_runtime(tmp_path)
    started = runtime._tool_started("shell_exec", {"command": "rm -rf /", "reason": "清理"}, "c1")
    finished = runtime._tool_finished(
        ToolMessage(
            content="命令被安全策略拒绝",
            tool_call_id="c1",
            name="shell_exec",
            artifact=ShellArtifact(
                ok=False, rejected=True, level=3, level_label="L3 危险"
            ).model_dump(),
        )
    )
    runtime._audit_tool_call(started, finished, "t1")

    record = read_records(runtime.audit_path)[0]
    assert record.kind == "tool_call"
    assert record.call_id == "c1"
    assert record.tool == "shell_exec"
    assert record.decision == "rejected"
    assert record.level == "L3 危险"
    assert record.args["command"] == "rm -rf /"
    assert record.ok is False


def test_audit_records_executed_tool_call(tmp_path) -> None:
    """自动执行的工具调用落审计：decision=auto，并记录退出码与耗时。"""
    runtime = _audited_runtime(tmp_path)
    started = runtime._tool_started("shell_exec", {"command": "ls -la"}, "c2")
    finished = runtime._tool_finished(
        ToolMessage(
            content="ok",
            tool_call_id="c2",
            name="shell_exec",
            artifact=ShellArtifact(
                ok=True, exit_code=0, duration_ms=12, level=0, level_label="L0 只读"
            ).model_dump(),
        )
    )
    runtime._audit_tool_call(started, finished, "t1")

    record = read_records(runtime.audit_path)[0]
    assert record.decision == "auto"
    assert record.exit_code == 0
    assert record.duration_ms == 12


def test_audit_never_stores_full_file_content(tmp_path) -> None:
    """审计日志不能把整个文件内容抄一遍。"""
    runtime = _audited_runtime(tmp_path)
    started = runtime._tool_started(
        "file_write", {"path": "a.py", "content": "x" * 5000, "reason": "写"}, "c3"
    )
    finished = runtime._tool_finished(
        ToolMessage(content="已创建", tool_call_id="c3", name="file_write",
                    artifact=FileArtifact(path="a.py", action="create", ok=True).model_dump())
    )
    runtime._audit_tool_call(started, finished, "t1")

    record = read_records(runtime.audit_path)[0]
    assert len(record.args["content"]) < 500
    assert "已截断" in record.args["content"]


def test_audit_records_file_change(tmp_path) -> None:
    """文件变更单独落一条 file_change 记录，含增删行与快照 id。"""
    runtime = _audited_runtime(tmp_path)
    changed = FileChanged(
        path="a.py", action="edit", added=3, removed=1, snapshot_id="snap1"
    )
    runtime._audit_file_change(changed, "t1")

    record = read_records(runtime.audit_path)[0]
    assert record.kind == "file_change"
    assert record.path == "a.py"
    assert (record.added, record.removed) == (3, 1)
    assert record.snapshot_id == "snap1"


def test_audit_records_are_thread_scoped(tmp_path) -> None:
    """审计可按 thread_id 过滤，未过滤时返回全部记录。"""
    runtime = _audited_runtime(tmp_path)
    runtime._audit(
        AuditRecord(ts=now_iso(), kind="run_start", thread_id="a", detail="hi")
    )
    runtime._audit(
        AuditRecord(ts=now_iso(), kind="run_start", thread_id="b", detail="hi")
    )
    assert len(read_records(runtime.audit_path, thread_id="a")) == 1
    assert len(read_records(runtime.audit_path)) == 2


def test_tool_started_and_finished_pair_by_call_id() -> None:
    """Started 与 Finished 靠 call_id 配对，并行调用的 id 不会串。"""
    runtime = _runtime()
    first = runtime._tool_started("shell_exec", {"command": "a"}, "id-1")
    second = runtime._tool_started("shell_exec", {"command": "b"}, "id-2")
    finished = runtime._tool_finished(
        ToolMessage(content="out", tool_call_id="id-2", name="shell_exec")
    )
    assert {first.call_id, second.call_id} == {"id-1", "id-2"}
    assert finished.call_id == "id-2"


def test_runtime_is_not_persistent_without_a_path(tmp_path) -> None:
    """checkpoint 用 :memory: 时运行不具备跨进程持久化。"""
    settings = Settings(_env_file=None, checkpoint_path=":memory:")
    runtime = AgentRuntime(settings, workspace="/tmp/ws", audit=AuditLogger(tmp_path))
    assert not runtime.persistent


# ---------------- 验证结果 → 事件 ----------------

def test_verification_maps_failure_with_issues() -> None:
    """验证失败事件把 issues 的 location 与 message 合成可读字符串。"""
    event = AgentRuntime._verification(
        {
            "status": "failed",
            "command": "python3 -m pytest -q",
            "summary": "1 failed",
            "issues": [{"location": "tests/a.py:3", "message": "assert 1 == 2"}],
        }
    )
    assert event.status == "failed"
    assert event.ok is False
    assert event.issues == ["tests/a.py:3 assert 1 == 2"]


def test_verification_ok_is_three_state() -> None:
    """`ok` 是三态：通过 / 失败 / **没验证**。

    `skipped` 与 `not_configured` 是「没做」—— 记成 True 会让验证缺口在账上
    看不出来，记成 False 又会被读成"改了但没通过"。取 None（未知/不适用）。
    路由那边另有口径（这两种不拦），两者刻意分开。
    """
    assert AgentRuntime._verification({"status": "ok"}).ok is True
    assert AgentRuntime._verification({"status": "failed"}).ok is False
    for status in ("skipped", "not_configured"):
        assert AgentRuntime._verification({"status": status}).ok is None


def test_verification_survives_missing_fields() -> None:
    """验证结果缺字段时默认 status=skipped、issues 为空。"""
    event = AgentRuntime._verification({})
    assert event.status == "skipped"
    assert event.issues == []


def test_explicit_workspace_is_normalized_without_touching_wsl() -> None:
    """显式 Windows 工作区被规范化为 /mnt/ 路径，不探测 WSL。"""
    runtime = AgentRuntime(Settings(_env_file=None), workspace="D:\\proj\\ws")
    assert runtime.workspace == "/mnt/d/proj/ws"


def test_workspace_override_reaches_tool_pathguard() -> None:
    """回归：工具的路径守卫从 settings 读工作区。

    若 --workspace 覆盖不写回 settings，工具会按旧根目录判边界，
    导致所有命令都被判「工作目录非法」。
    """
    settings = Settings(_env_file=None)
    assert settings.wsl_workspace == ""
    runtime = AgentRuntime(settings, workspace="/mnt/d/proj/ws")
    assert runtime.effective_settings.wsl_workspace == "/mnt/d/proj/ws"
    # 原配置对象不被就地修改
    assert settings.wsl_workspace == ""


def test_packed_artifact_survives_tool_message_roundtrip() -> None:
    """ToolMessage 要能进 checkpoint，artifact 必须是普通 dict。"""
    _, artifact = unpack(pack("text", ShellArtifact(command="ls", ok=True)))
    message = ToolMessage(content="text", tool_call_id="1", name="shell_exec", artifact=artifact)
    assert isinstance(message.artifact, dict)


def test_context_trim_event_carries_budget_and_reported_tokens() -> None:
    """状态栏的上下文监控依赖这些字段，缺了就只能显示估算值。"""

    class _Map(EventMapMixin):
        """仅继承事件映射 mixin 的最小测试类。"""

        pass

    context = SimpleNamespace(progress={})
    response = SimpleNamespace(usage_metadata={"input_tokens": 4321})
    update = {
        "messages": [response],
        "context_trim": {
            "node": "act",
            "trimmed": 0,
            "before_chars": 50_000,
            "after_chars": 50_000,
            "before_tokens": 12_500,
            "after_tokens": 12_500,
            "escalated": False,
            "budget_chars": 60_000,
            "budget_tokens": 0,
        },
    }

    events = list(_Map()._update_events(context, "unknown", update))

    assert len(events) == 1
    event = events[0]
    assert event.type == "context_trimmed"
    assert event.after_tokens == 12_500
    assert event.budget_chars == 60_000
    assert event.budget_tokens == 0
    assert event.reported_tokens == 4321
