"""有副作用工具的执行日志。"""

from __future__ import annotations

import json

from ubismart.session.tool_journal import (
    ToolJournal,
    replayed_artifact,
    unknown_result_artifact,
)


def test_started_without_finished_is_unknown(tmp_path) -> None:
    journal = ToolJournal(tmp_path / "journal.jsonl")
    journal.begin("t1", "c1", "shell_exec", {"command": "rm x"})

    record = journal.lookup("t1", "c1")

    assert record is not None
    assert record["event"] == "started"


def test_finished_result_can_be_replayed(tmp_path) -> None:
    journal = ToolJournal(tmp_path / "journal.jsonl")
    journal.begin("t1", "c1", "shell_exec", {"command": "touch x"})
    # 先查一次建立索引，再验证 finish 会更新同一份索引。
    assert journal.lookup("t1", "c1")["event"] == "started"
    journal.finish(
        "t1",
        "c1",
        "shell_exec",
        ok=True,
        content="done",
        artifact={"ok": True, "tool": "shell_exec"},
    )

    record = journal.lookup("t1", "c1")

    assert record is not None
    assert record["event"] == "finished"
    assert record["content"] == "done"
    artifact = replayed_artifact(record, "shell_exec")
    assert artifact["replayed"] is True
    assert artifact["ok"] is True


def test_calls_are_scoped_by_thread_and_call_id(tmp_path) -> None:
    journal = ToolJournal(tmp_path / "journal.jsonl")
    journal.finish(
        "t1", "c1", "shell_exec", ok=True, content="one", artifact=None
    )
    journal.finish(
        "t2", "c1", "shell_exec", ok=True, content="two", artifact=None
    )

    assert journal.lookup("t1", "c1")["content"] == "one"
    assert journal.lookup("t2", "c1")["content"] == "two"
    assert journal.lookup("t3", "c1") is None


def test_disabled_journal_is_a_noop(tmp_path) -> None:
    journal = ToolJournal(tmp_path / "journal.jsonl", enabled=False)
    journal.begin("t1", "c1", "shell_exec", {})

    assert journal.lookup("t1", "c1") is None
    assert not (tmp_path / "journal.jsonl").exists()


def test_unknown_artifact_is_explicitly_not_a_success() -> None:
    artifact = unknown_result_artifact("shell_exec")
    assert artifact["ok"] is None
    assert artifact["interrupted"] is True


def test_finish_records_args_sha_for_lookup(tmp_path) -> None:
    journal = ToolJournal(tmp_path / "journal.jsonl")
    args = {"path": "a.py", "content": "x"}
    journal.begin("t1", "c1", "file_write", args)
    journal.finish(
        "t1",
        "c1",
        "file_write",
        ok=True,
        content="done",
        artifact={"ok": True},
        args=args,
    )

    record = journal.lookup(
        "t1", "c1", tool="file_write", args=args
    )

    assert record is not None
    assert record["event"] == "finished"


def test_lookup_rejects_a_reused_call_id_with_different_args(tmp_path) -> None:
    """同一 thread/call_id 换了参数，不能把上一轮结果当成这一轮的回放。"""
    journal = ToolJournal(tmp_path / "journal.jsonl")
    old_args = {"path": "a.py", "content": "old"}
    new_args = {"path": "b.py", "content": "new"}
    journal.begin("t1", "c1", "file_write", old_args)
    journal.finish(
        "t1",
        "c1",
        "file_write",
        ok=True,
        content="old result",
        artifact={"ok": True},
        args=old_args,
    )

    assert journal.lookup("t1", "c1", tool="file_write", args=new_args) is None
    assert (
        journal.lookup("t1", "c1", tool="file_write", args=old_args)
        is not None
    )


def test_lookup_rejects_a_different_tool(tmp_path) -> None:
    journal = ToolJournal(tmp_path / "journal.jsonl")
    args = {"path": "a.py"}
    journal.finish(
        "t1",
        "c1",
        "file_write",
        ok=True,
        content="done",
        artifact={"ok": True},
        args=args,
    )

    assert journal.lookup("t1", "c1", tool="file_edit", args=args) is None


def test_lookup_legacy_finished_record_falls_back_to_tool_match(tmp_path) -> None:
    """旧日志没有 args_sha：保留按 tool 匹配的崩溃恢复能力。"""
    path = tmp_path / "journal.jsonl"
    path.write_text(
        json.dumps(
            {
                "event": "finished",
                "thread_id": "t1",
                "call_id": "c1",
                "tool": "shell_exec",
                "ok": True,
                "content": "legacy",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    journal = ToolJournal(path)

    record = journal.lookup(
        "t1", "c1", tool="shell_exec", args={"command": "anything"}
    )

    assert record is not None
    assert record["content"] == "legacy"


def test_finished_journal_redacts_secrets(tmp_path) -> None:
    path = tmp_path / "journal.jsonl"
    journal = ToolJournal(path)
    secret = "sk-" + "a" * 32
    journal.begin("t1", "c1", "shell_exec", {"command": "env"})
    journal.finish(
        "t1",
        "c1",
        "shell_exec",
        ok=True,
        content=f"API_KEY={secret}",
        artifact={"ok": True, "output": f"password=hunter2hunter2 {secret}"},
    )

    text = path.read_text(encoding="utf-8")

    assert secret not in text
    assert "hunter2hunter2" not in text
    assert "[REDACTED" in text

    # 重放仍然拿到合法 JSON（脱敏后 artifact 仍可解析）。
    record = journal.lookup("t1", "c1")
    artifact = replayed_artifact(record, "shell_exec")
    assert artifact["ok"] is True
    assert artifact["replayed"] is True
