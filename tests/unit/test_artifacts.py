"""工具产物信封的编解码与 kind 判别。

`pack` 把可读文本与结构化 artifact 合成一个 JSON 信封，`unpack` 容错地拆回；
`parse_artifact` 再按 kind 分派到具体产物模型。重点是：非信封输入原样透传，
畸形 artifact 不抛异常，避免拖垮事件层。
"""

from __future__ import annotations

import json

from ubismart.tools.artifacts import (
    CallArtifact,
    FileArtifact,
    InterruptedArtifact,
    ShellArtifact,
    pack,
    parse_artifact,
    unpack,
)


def test_pack_is_json_with_both_keys() -> None:
    """信封只有 text 与 artifact 两个键，artifact 是模型序列化后的 dict。"""
    raw = pack("hello", ShellArtifact(command="ls", ok=True, exit_code=0))
    data = json.loads(raw)
    assert set(data) == {"text", "artifact"}
    assert data["text"] == "hello"
    assert data["artifact"]["exit_code"] == 0


def test_pack_keeps_chinese_readable_and_accepts_plain_dict() -> None:
    """中文不转义、可直接传 dict，便于日志与审计阅读。"""
    raw = pack("命令被拒绝", {"ok": False})
    assert "命令被拒绝" in raw  # ensure_ascii=False，日志里可读
    assert unpack(raw) == ("命令被拒绝", {"ok": False})


def test_roundtrip() -> None:
    """pack 后 unpack 能还原文本与 artifact 字段。"""
    artifact = ShellArtifact(
        command="echo hi", ok=True, exit_code=0, level=0, level_label="L0 只读"
    )
    text, parsed = unpack(pack("管道\n输出", artifact))
    assert text == "管道\n输出"
    assert parsed == artifact.model_dump()


def test_plain_string_passes_through() -> None:
    """不带 artifact 的工具原样返回。"""
    assert unpack("just text") == ("just text", None)


def test_other_json_is_not_mistaken_for_envelope() -> None:
    """普通 JSON、缺键或多余键都不被误判为信封，原样返回。"""
    assert unpack('{"a": 1}') == ('{"a": 1}', None)
    assert unpack('{"text": "x"}') == ('{"text": "x"}', None)
    assert unpack('{"text": "x", "artifact": 1, "extra": 2}') == (
        '{"text": "x", "artifact": 1, "extra": 2}',
        None,
    )
    assert unpack("[1, 2]") == ("[1, 2]", None)


def test_non_dict_artifact_is_discarded() -> None:
    """artifact 不是 dict 时只取文本，丢弃 artifact。"""
    raw = json.dumps({"text": "t", "artifact": "not-a-dict"})
    assert unpack(raw) == ("t", None)


def test_non_string_input() -> None:
    """非字符串输入转成字符串，不抛异常。"""
    assert unpack(None) == ("None", None)


# ---------------- kind 判别 ----------------

def test_parse_artifact_dispatches_on_kind() -> None:
    """按 kind 字段分派到 shell/file/call/interrupted 对应模型。"""
    shell = parse_artifact(ShellArtifact(command="ls", ok=True).model_dump())
    assert isinstance(shell, ShellArtifact)
    assert shell.command == "ls"

    file = parse_artifact(FileArtifact(path="a.py", action="edit", added=2).model_dump())
    assert isinstance(file, FileArtifact)
    assert file.added == 2

    call = parse_artifact(
        CallArtifact(tool="git_commit", ok=False, rejected=True, level=2).model_dump()
    )
    assert isinstance(call, CallArtifact)
    assert call.tool == "git_commit"
    assert call.rejected is True

    interrupted = parse_artifact(
        InterruptedArtifact(tool="shell_exec").model_dump()
    )
    assert isinstance(interrupted, InterruptedArtifact)
    assert interrupted.ok is None
    assert interrupted.interrupted is True


def test_parse_artifact_rejects_unknown_and_malformed() -> None:
    """未知 kind 与字段类型非法的情况都返回 None，不抛异常。"""
    assert parse_artifact(None) is None
    assert parse_artifact("nope") is None
    assert parse_artifact({}) is None
    assert parse_artifact({"kind": "unknown"}) is None
    # 字段类型不合法时要兜住，不能让事件层崩掉
    assert parse_artifact({"kind": "file", "added": "not-an-int"}) is None


def test_file_artifact_defaults_are_safe() -> None:
    """默认值偏向「未成功、未快照」，避免缺字段时被误读为成功写。"""
    artifact = FileArtifact()
    assert artifact.ok is False
    assert artifact.rejected is False
    assert artifact.snapshot_id is None
    assert artifact.diff == ""
