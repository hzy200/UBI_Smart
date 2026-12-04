"""审计日志：写入/读取、按天轮转、尾部扫描、脱敏与外部导出。

覆盖 JSONL 追加写与 fsync、按 thread 过滤与 limit 取最近、片段合并、
坏行跳过、参数脱敏，以及 syslog/webhook 导出的失败计数。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ubismart.audit import (
    AuditError,
    AuditLogger,
    AuditRecord,
    read_records,
    read_records_many,
)
from ubismart.audit.logger import now_iso, sanitize_args, truncate


def _today() -> str:
    """返回当前 UTC 日期字符串。"""
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _record(**kwargs) -> AuditRecord:
    """构造带默认时间、类型与线程的审计记录。"""
    base = {"ts": now_iso(), "kind": "tool_call", "thread_id": "t1"}
    return AuditRecord(**{**base, **kwargs})


# ---------------- 写入与读取 ----------------

def test_write_then_read(tmp_path) -> None:
    """写入多条记录后按顺序读出，tool 字段保持写入顺序。"""
    logger = AuditLogger(tmp_path)
    logger.write(_record(tool="shell_exec", decision="auto", ok=True))
    logger.write(_record(tool="file_edit", decision="auto", ok=True))

    records = read_records(logger.path)
    assert [r.tool for r in records] == ["shell_exec", "file_edit"]


def test_write_fsyncs_each_record(tmp_path, monkeypatch) -> None:
    """每条记录写盘都调用一次 fsync，确保崩溃前已落盘。"""
    import ubismart.audit.logger as audit_logger

    calls: list[int] = []
    monkeypatch.setattr(
        audit_logger.os, "fsync", lambda fd: calls.append(int(fd))
    )
    logger = AuditLogger(tmp_path)
    logger.write(_record(tool="shell_exec"))
    assert len(calls) == 1


def test_file_is_append_only_jsonl(tmp_path) -> None:
    """日志是逐行 JSON 的追加文件，行数等于写入次数。"""
    logger = AuditLogger(tmp_path)
    logger.write(_record(tool="a"))
    logger.write(_record(tool="b"))

    lines = logger.path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["tool"] == "a"


def test_creates_directory_on_demand(tmp_path) -> None:
    """目标目录不存在时按需逐级创建。"""
    logger = AuditLogger(tmp_path / "nested" / "deeper")
    logger.write(_record())
    assert logger.path.exists()


def test_disabled_logger_writes_nothing(tmp_path) -> None:
    """enabled=False 时不写任何文件。"""
    logger = AuditLogger(tmp_path, enabled=False)
    logger.write(_record())
    assert not logger.path.exists()


def test_write_failure_raises(tmp_path) -> None:
    """审计有缺口必须显式失败，不能静默丢记录。"""
    blocker = tmp_path / "blocked"
    blocker.write_text("I am a file, not a directory", encoding="utf-8")
    logger = AuditLogger(blocker / "audit")
    with pytest.raises(AuditError):
        logger.write(_record())


# ---------------- 读取健壮性 ----------------

def test_filter_by_thread(tmp_path) -> None:
    """按 thread_id 过滤只返回该线程记录，不加过滤返回全部。"""
    logger = AuditLogger(tmp_path)
    logger.write(_record(thread_id="a", tool="t"))
    logger.write(_record(thread_id="b", tool="t"))
    logger.write(_record(thread_id="a", tool="t"))

    assert len(read_records(logger.path, thread_id="a")) == 2
    assert len(read_records(logger.path, thread_id="b")) == 1
    assert len(read_records(logger.path)) == 3


def test_limit_returns_most_recent(tmp_path) -> None:
    """limit 从尾部取最近 N 条，返回结果仍保持时间顺序。"""
    logger = AuditLogger(tmp_path)
    for i in range(5):
        logger.write(_record(tool=f"tool{i}"))
    assert [r.tool for r in read_records(logger.path, limit=2)] == ["tool3", "tool4"]


def test_corrupt_lines_are_skipped(tmp_path) -> None:
    """日志是事后排查用的，不能因为一行坏数据就读不出来。"""
    logger = AuditLogger(tmp_path)
    logger.write(_record(tool="good1"))
    with logger.path.open("a", encoding="utf-8") as handle:
        handle.write("not json at all\n\n")
    logger.write(_record(tool="good2"))

    assert [r.tool for r in read_records(logger.path)] == ["good1", "good2"]


def test_missing_file_returns_empty(tmp_path) -> None:
    """文件不存在时读取返回空列表而非报错。"""
    assert read_records(tmp_path / "nope.jsonl") == []


# ---------------- 按大小轮转 ----------------

def test_rotation_is_off_by_default(tmp_path) -> None:
    """未设 max_bytes 时不轮转，当天只有首片文件。"""
    logger = AuditLogger(tmp_path)
    for i in range(3):
        logger.write(_record(tool=f"t{i}"))
    assert logger.files_today() == [logger.path]
    assert [r.tool for r in read_records(logger.path)] == ["t0", "t1", "t2"]


def test_rotation_splits_when_file_exceeds_limit(tmp_path) -> None:
    """设极小 max_bytes 时每条都开新片，片号按序递增。"""
    logger = AuditLogger(tmp_path, max_bytes=1)  # 每条都超限 → 每条开一片
    for i in range(3):
        logger.write(_record(tool=f"t{i}"))
    files = logger.files_today()
    assert [p.name for p in files] == [
        f"{_today()}.jsonl",
        f"{_today()}.1.jsonl",
        f"{_today()}.2.jsonl",
    ]


def test_read_records_reads_from_the_tail_without_full_parse(tmp_path) -> None:
    """尾部读取遇到坏行仍能跳过，且在无尾换行时正确读出最后一条。"""
    path = tmp_path / "big.jsonl"
    lines = [
        _record(tool=f"t{i}").model_dump_json() for i in range(5000)
    ]
    lines.insert(2500, "{broken json")
    # 故意不写尾换行，覆盖最后一行没有 \n 的情况。
    path.write_text("\n".join(lines), encoding="utf-8")

    records = read_records(path, limit=3)

    assert [r.tool for r in records] == ["t4997", "t4998", "t4999"]


def test_tail_read_keeps_scanning_for_thread_matches(tmp_path) -> None:
    """尾部读取按 thread 过滤时会继续回溯，直到凑够该线程的记录。"""
    path = tmp_path / "mixed.jsonl"
    lines = []
    for i in range(2000):
        thread = "a" if i % 2 == 0 else "b"
        lines.append(
            _record(thread_id=thread, tool=f"t{i}").model_dump_json()
        )
    path.write_text("\n".join(lines), encoding="utf-8")

    records = read_records(path, thread_id="a", limit=3)

    assert [r.tool for r in records] == ["t1994", "t1996", "t1998"]


def test_read_records_many_merges_pieces_in_order(tmp_path) -> None:
    """多个片段按时间序合并，limit 取合并后的最近 N 条。"""
    logger = AuditLogger(tmp_path, max_bytes=1)
    for i in range(3):
        logger.write(_record(tool=f"t{i}"))
    merged = read_records_many(logger.files_today())
    assert [r.tool for r in merged] == ["t0", "t1", "t2"]
    assert [r.tool for r in read_records_many(logger.files_today(), limit=2)] == ["t1", "t2"]


def test_active_piece_is_not_rescanned_on_every_write(tmp_path) -> None:
    """写入侧每写一条就扫一次目录是纯浪费：目录在一天之内不会自己长出新天文件。

    做法是把「当天该写哪一片」缓存住，只在跨天或写满时才重新扫。
    这里把 files_today 换成会炸的桩：若还在每条记录都扫，第二条就写不进去。
    """
    logger = AuditLogger(tmp_path, max_bytes=10_000_000)  # 开了轮转才走扫目录那条路
    logger.write(_record(tool="t0"))

    def explode() -> list:
        """写入侧再次扫描目录时立即失败。"""
        raise AssertionError("写入不该再扫一次目录")

    logger.files_today = explode  # type: ignore[method-assign]
    logger.write(_record(tool="t1"))

    assert [r.tool for r in read_records(logger.path)] == ["t0", "t1"]


def test_active_piece_advances_when_the_cached_one_fills(tmp_path) -> None:
    """写满了才换片 —— 缓存不能把轮转本身也缓存掉。"""
    logger = AuditLogger(tmp_path, max_bytes=1)
    for i in range(3):
        logger.write(_record(tool=f"t{i}"))
    assert [p.name for p in logger.files_today()] == [
        f"{_today()}.jsonl",
        f"{_today()}.1.jsonl",
        f"{_today()}.2.jsonl",
    ]


def test_active_piece_follows_a_new_day(tmp_path) -> None:
    """缓存按天失效：跨天之后必须换文件，否则记录会写进昨天那一片。"""
    logger = AuditLogger(tmp_path)
    logger._day = lambda: "2026-01-01"  # type: ignore[method-assign]
    logger.write(_record(tool="yesterday"))
    logger._day = lambda: "2026-01-02"  # type: ignore[method-assign]
    logger.write(_record(tool="today"))

    assert (tmp_path / "2026-01-01.jsonl").read_text(encoding="utf-8").count("yesterday") == 1
    assert (tmp_path / "2026-01-02.jsonl").read_text(encoding="utf-8").count("today") == 1


def test_directory_is_created_once(tmp_path, monkeypatch) -> None:
    """每条记录都 mkdir(parents=True) 同样是浪费；建一次就够。"""
    calls: list[Path] = []
    original = Path.mkdir

    def counting(self, *args, **kwargs):  # noqa: ANN001
        """记录 mkdir 调用后转交原实现。"""
        calls.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", counting)
    logger = AuditLogger(tmp_path / "nested")
    for i in range(4):
        logger.write(_record(tool=f"t{i}"))

    assert len(calls) == 1
    assert logger.path.exists()


def test_files_today_sorts_numeric_indices(tmp_path) -> None:
    """片号要按数字排序：字典序会把 .10 排到 .2 前面。"""
    day = _today()
    for name in (f"{day}.jsonl", f"{day}.2.jsonl", f"{day}.10.jsonl"):
        (tmp_path / name).write_text("", encoding="utf-8")
    names = [p.name for p in AuditLogger(tmp_path).files_today()]
    assert names == [f"{day}.jsonl", f"{day}.2.jsonl", f"{day}.10.jsonl"]


# ---------------- 脱敏 ----------------

def test_sanitize_truncates_long_values() -> None:
    """file_write 的 content 是整个文件，原样落库会让日志爆炸。"""
    args = sanitize_args({"path": "a.py", "content": "x" * 5000})
    assert args["path"] == "a.py"
    assert len(args["content"]) < 500
    assert "已截断，原长 5000" in args["content"]


def test_sanitize_keeps_short_values_intact() -> None:
    """短参数原样保留，不被截断。"""
    args = {"command": "ls -la", "reason": "看看目录"}
    assert sanitize_args(args) == args


def test_sanitize_preserves_non_string_values() -> None:
    """非字符串参数（数字/布尔/None）保持不变，只截断字符串。"""
    args = {"offset": 3, "replace_all": True, "empty": None}
    assert sanitize_args(args) == args


def test_truncate_detail() -> None:
    """truncate 对短文本原样返回，对超长文本追加截断标记。"""
    assert truncate("short") == "short"
    assert "已截断" in truncate("y" * 5000)


def test_record_serializes_without_none_noise() -> None:
    """exclude_none 序列化时省略 None 字段，日志更紧凑。"""
    payload = _record(tool="shell_exec", exit_code=0).model_dump_json(exclude_none=True)
    assert "exit_code" in payload
    assert "snapshot_id" not in payload  # None 字段不落库，日志更紧凑


class _FakeSocket:
    """记录 UDP 发送内容、可切换成发送抛错的假 socket。"""

    sent: list[tuple[bytes, tuple[str, int]]] = []
    fail = False

    def __enter__(self):
        """进入上下文时返回自身。"""
        return self

    def __exit__(self, *args) -> bool:
        """退出上下文，不抑制异常。"""
        return False

    def sendto(self, data: bytes, address: tuple[str, int]) -> None:
        """必要时抛错，否则记录 UDP 发送内容。"""
        if _FakeSocket.fail:
            raise OSError("unreachable")
        _FakeSocket.sent.append((data, address))


def test_syslog_export_and_invalid_address(tmp_path, monkeypatch) -> None:
    """syslog 导出把记录发到 host:port；发送失败只计数不抛；非法地址构造时报错。"""
    import ubismart.audit.logger as audit_logger

    _FakeSocket.sent = []
    _FakeSocket.fail = False
    monkeypatch.setattr(
        audit_logger.socket, "socket", lambda *_a, **_k: _FakeSocket()
    )
    logger = AuditLogger(
        tmp_path, syslog_address="127.0.0.1:5514"
    )
    logger.write(_record(tool="shell_exec"))
    assert len(_FakeSocket.sent) == 1
    payload, address = _FakeSocket.sent[0]
    assert address == ("127.0.0.1", 5514)
    assert json.loads(payload.decode("utf-8"))["tool"] == "shell_exec"

    _FakeSocket.fail = True
    logger.write(_record(tool="file_read"))
    assert len(_FakeSocket.sent) == 1

    with pytest.raises(ValueError, match="host:port"):
        AuditLogger(tmp_path, syslog_address="bad")


def test_webhook_delivery_and_failure_count(tmp_path, monkeypatch) -> None:
    """webhook 带 Bearer token 投递；投递失败只累加静默失败计数。"""
    import ubismart.audit.logger as audit_logger
    from ubismart.platform import observability

    seen = {}

    class _Resp:
        """最小 HTTP 响应桩，提供上下文与 read。"""
        def __enter__(self):
            """进入上下文时返回自身。"""
            return self

        def __exit__(self, *args) -> bool:
            """退出上下文，不抑制异常。"""
            return False

        def read(self, _n: int) -> bytes:
            """返回空 JSON 响应体。"""
            return b"{}"

    def fake_urlopen(request, timeout=3):
        """记录 webhook 请求的 URL、数据与鉴权头。"""
        seen["url"] = request.full_url
        seen["data"] = request.data
        seen["auth"] = request.headers.get("Authorization")
        return _Resp()

    monkeypatch.setattr(
        audit_logger.urllib.request, "urlopen", fake_urlopen
    )
    logger = AuditLogger(
        tmp_path,
        webhook_url="http://siem.local/audit",
        webhook_token="secret",
    )
    logger._deliver_webhook('{"tool":"shell_exec"}')
    assert seen["url"] == "http://siem.local/audit"
    assert b"shell_exec" in seen["data"]
    assert seen["auth"] == "Bearer secret"

    before = observability.snapshot()["agent_silent_failures_total"]

    def boom(*_args, **_kwargs):
        """模拟 webhook 投递失败。"""
        raise OSError("down")

    monkeypatch.setattr(audit_logger.urllib.request, "urlopen", boom)
    logger._deliver_webhook("{}")
    after = observability.snapshot()["agent_silent_failures_total"]
    assert after == before + 1
