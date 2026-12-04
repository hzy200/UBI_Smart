"""审计日志：按天一个 JSONL 文件，追加写。

设计取舍
--------
- **失败就报错，不静默丢弃。** 这个项目的卖点之一就是可审计，
  一条悄悄丢掉的记录比一次失败的运行更糟。写失败会抛 `AuditError`，
  由 runtime 转成 `RunFailed` 事件。
- **参数先脱敏再落库。** `file_write` 的 content 可能是整个文件，
  原样写进日志会让日志膨胀且泄露内容，因此统一截断。
- **写入口只有 runtime。** 审计在宿主侧由 runtime 调用 `write` 产生，
  前端只能读取，无法绕过或伪造；沙箱内的命令也改不到宿主审计目录。
- **异步化不放松失败语义。** `async_write=True` 只是把阻塞移到一个有界队列
  加专用写线程；队列满或后台出错时 `write`/`flush` 仍显式抛 `AuditError`。
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import secrets as _secrets
import socket
import threading
import time
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from ubismart.audit.models import AuditRecord
from ubismart.platform.filelock import FileLock
from ubismart.platform.observability import inc
from ubismart.security.secrets import redact_secrets

MAX_ARG_CHARS = 400
MAX_DETAIL_CHARS = 2_000

# 当天审计文件的命名：`<date>.jsonl`（首片）与 `<date>.<n>.jsonl`（轮转片）
_PIECE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\.(\d+))?\.jsonl$")


def audit_files_by_day(directory: str | Path) -> dict[str, list[Path]]:
    """审计目录下的所有片段，**按天分组**，组内按片号升序（首片在前）。

    要分组而不是平铺，是因为「回溯最近 N 天」和「取最近 N 个文件」在启用轮转
    （`audit_max_mb > 0`）之后不是一回事：一天会产出 `<date>.1.jsonl`、
    `<date>.2.jsonl`…后者会被轮转片吃掉配额，更早的会话就静默消失了。
    """
    root = Path(directory)
    if not root.exists():
        return {}
    grouped: dict[str, list[tuple[int, Path]]] = {}
    for candidate in root.glob("*.jsonl"):
        match = _PIECE_RE.match(candidate.name)
        if not match:
            continue
        grouped.setdefault(match.group(1), []).append((int(match.group(2) or 0), candidate))
    return {
        day: [path for _, path in sorted(pieces, key=lambda item: item[0])]
        for day, pieces in grouped.items()
    }


def _next_piece(day: str, path: Path) -> Path:
    """`path` 之后的下一片：`<day>.jsonl` → `<day>.1.jsonl` → `<day>.2.jsonl`。"""
    match = _PIECE_RE.match(path.name)
    index = int(match.group(2) or 0) if match else 0
    return path.with_name(f"{day}.{index + 1}.jsonl")


class AuditError(RuntimeError):
    """审计写入失败。"""


def _sanitize_value(value, max_chars: int):
    """递归脱敏/截断参数值：字符串走 `truncate`，容器保持结构逐项处理。"""
    if isinstance(value, str):
        return truncate(value, max_chars)
    if isinstance(value, dict):
        return {
            str(key): _sanitize_value(item, max_chars)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, max_chars) for item in value]
    return value


def sanitize_args(args: dict, max_chars: int = MAX_ARG_CHARS) -> dict:
    """先脱敏 secret，再截断过长参数（尤其是 file_write 的 content）。"""
    return {
        str(key): _sanitize_value(value, max_chars)
        for key, value in args.items()
    }


def truncate(text: str, max_chars: int = MAX_DETAIL_CHARS) -> str:
    """先脱敏再按字符上限截断，并标注原长。"""
    text = redact_secrets(text)
    return (
        text
        if len(text) <= max_chars
        else f"{text[:max_chars]}…<已截断，原长 {len(text)}>"
    )


def _canonical_record(record: AuditRecord) -> str:
    """哈希入参的规范化序列化：固定键排序与分隔符，保证跨进程可复现。

    改动字段顺序/序列化方式会使历史记录的哈希无法复算，等同破坏整条链。
    """
    payload = record.model_dump(
        exclude={"prev_hash", "hash"}, exclude_none=True
    )
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def record_hash(record: AuditRecord, prev_hash: str) -> str:
    """计算本条记录的链式哈希：`sha256(prev_hash + 规范化内容)`。"""
    material = f"{prev_hash}\n{_canonical_record(record)}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _read_last_hash(path: Path) -> str:
    """读取一个片段最后一条有效记录的 hash；空/不存在返回空串。"""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            if size <= 0:
                return ""
            handle.seek(max(0, size - 65_536))
            data = handle.read()
    except OSError:
        return ""
    for raw in reversed(data.splitlines()):
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict):
            return str(payload.get("hash", "") or "")
    return ""


def _previous_piece(path: Path) -> Path | None:
    """轮转链上的前一片；首片或文件名不匹配时返回 None。"""
    match = _PIECE_RE.match(path.name)
    if match is None:
        return None
    index = int(match.group(2) or 0)
    if index <= 0:
        return None
    if index == 1:
        return path.with_name(f"{match.group(1)}.jsonl")
    return path.with_name(f"{match.group(1)}.{index - 1}.jsonl")


def _chain_head(path: Path) -> str:
    """当前片段若为空，链头来自上一片；不扫整个目录。"""
    head = _read_last_hash(path)
    if head:
        return head
    previous = _previous_piece(path)
    while previous is not None:
        head = _read_last_hash(previous)
        if head:
            return head
        previous = _previous_piece(previous)
    return ""


def _check_record(
    record: AuditRecord,
    expected_prev: str,
    *,
    name: str,
    lineno: int,
    started: bool,
) -> tuple[bool, str, str, str]:
    """校验单条审计记录。

    返回 `(ok, message, kind, expected_prev)`；`kind` 为 `"fail"` /
    `"skip"`（legacy 无 hash，跳过）/ `"ok"`（已校验，链尾前移）。
    """
    if not record.hash:
        if started:
            return False, f"{name}:{lineno} 链中断：缺少 hash", "fail", expected_prev
        return True, "", "skip", expected_prev
    if record.prev_hash != expected_prev:
        return (
            False,
            f"{name}:{lineno} 链中断：prev_hash 不匹配",
            "fail",
            expected_prev,
        )
    computed = record_hash(record, expected_prev)
    if not _secrets.compare_digest(record.hash, computed):
        return (
            False,
            f"{name}:{lineno} 内容哈希不匹配（可能被篡改）",
            "fail",
            expected_prev,
        )
    return True, "", "ok", record.hash


def verify_audit_files(paths: list[Path]) -> tuple[bool, str]:
    """验证审计哈希链。

    返回 `(ok, message)`。旧日志没有 hash 字段：在遇到第一条 hashed 记录
    之前按 legacy 跳过；一旦进入链，后续任何缺 hash/断链/内容改动都失败。
    """
    expected_prev = ""
    started = False
    checked = 0
    for path in paths:
        try:
            handle = path.open("r", encoding="utf-8")
        except OSError as exc:
            return False, f"无法读取 {path}：{exc}"
        with handle:
            for lineno, line in enumerate(handle, start=1):
                text = line.strip()
                if not text:
                    continue
                try:
                    record = AuditRecord.model_validate_json(text)
                except ValueError:
                    return False, f"{path.name}:{lineno} 无法解析"
                ok, message, kind, expected_prev = _check_record(
                    record,
                    expected_prev,
                    name=path.name,
                    lineno=lineno,
                    started=started,
                )
                if not ok:
                    return False, message
                if kind == "skip":
                    continue
                started = True
                checked += 1
    if not started:
        return True, "仅包含 legacy 记录，没有可验证的哈希链"
    return True, f"哈希链完整（{checked} 条带 hash 的记录）"


def now_iso() -> str:
    """当前 UTC 时间的 ISO 字符串（秒精度），用作记录的 `ts`。"""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _parse_syslog(address: str) -> tuple[str, int] | None:
    """解析 `host:port` 形式的 syslog 地址；空值返回 None，格式非法抛 ValueError。"""
    text = str(address or "").strip()
    if not text:
        return None
    host, sep, port = text.rpartition(":")
    if not sep or not host:
        raise ValueError(
            f"AGENT_AUDIT_SYSLOG_ADDRESS 必须是 host:port：{text!r}"
        )
    try:
        return host.strip("[]"), int(port)
    except ValueError as exc:
        raise ValueError(
            f"AGENT_AUDIT_SYSLOG_ADDRESS 端口非法：{text!r}"
        ) from exc


class AuditLogger:
    """按天分文件的追加式审计日志。

    `max_bytes > 0` 时按大小轮转：当天写满一片就开下一片（`<date>.1.jsonl`、
    `<date>.2.jsonl`…），避免单文件无上限增长。读取用 `files_today()` 把当天的
    所有片段拼起来。
    """

    def __init__(
        self,
        directory: str | Path,
        *,
        enabled: bool = True,
        max_bytes: int = 0,
        syslog_address: str = "",
        webhook_url: str = "",
        webhook_token: str = "",
        async_write: bool = False,
        queue_size: int = 10_000,
    ) -> None:
        """初始化日志目录、轮转上限与可选 syslog/webhook 输出。"""
        self.directory = Path(directory)
        self.enabled = enabled
        self.max_bytes = max_bytes
        self._syslog = _parse_syslog(syslog_address)
        self.webhook_url = str(webhook_url or "").strip()
        self.webhook_token = str(webhook_token or "")
        self._webhook_queue: queue.Queue[str] | None = None
        self._webhook_thread: threading.Thread | None = None
        # 控制面不阻塞：有界队列 + 专用写线程。失败不静默 —— `write`
        # 在队列满或已记录异步错误时立即抛 AuditError，`flush` 负责收尾。
        self.async_write = bool(async_write)
        self._write_queue: queue.Queue[AuditRecord] | None = None
        self._writer_thread: threading.Thread | None = None
        self._write_error: BaseException | None = None
        self._pending = 0
        self._pending_cond = threading.Condition()
        if self.async_write and self.enabled:
            self._write_queue = queue.Queue(maxsize=max(1, int(queue_size)))
            self._writer_thread = threading.Thread(
                target=self._writer_loop,
                name="audit-writer",
                daemon=True,
            )
            self._writer_thread.start()
        # 「当天该写哪一片」的缓存。只在跨天或需要换片时才重新扫目录 ——
        # 一个任务上百条记录，每条都 glob 一次纯属浪费（见 C5）。
        self._active: tuple[str, Path] | None = None
        # 目录只需建一次；运行中途被删掉的话下一次 open 会失败并照常报错
        self._dir_ready = False

    def _day(self) -> str:
        """当前 UTC 日期字符串，决定写入哪一天的分片。"""
        return datetime.now(UTC).strftime("%Y-%m-%d")

    @property
    def path(self) -> Path:
        """当天首个文件（也是未启用轮转时的唯一文件）。"""
        return self.directory / f"{self._day()}.jsonl"

    def files_today(self) -> list[Path]:
        """当天全部片段，按片号升序（首片在前）。

        这是**给外部读**用的（TUI 的 `/audit` 要列出当天的每一片），所以不缓存。
        写入侧走 `_active_path()`，那里才做缓存。
        """
        return audit_files_by_day(self.directory).get(self._day()) or [self.path]

    def _active_path(self) -> Path:
        """当前应写入的片段；未启用轮转或未写满时就是当天首个文件。

        缓存的是"最近写过的那一片"，判满只做一次 `stat()`（比扫目录便宜得多），
        跨天或写满时才推进片号。外部另起了更高的片号时也由 stat 循环兜住。
        """
        day = self._day()
        if self.max_bytes <= 0:
            return self.directory / f"{day}.jsonl"

        known_day, target = self._active or ("", None)
        if target is None or known_day != day:
            target = self.files_today()[-1]
        while target.exists() and target.stat().st_size >= self.max_bytes:
            target = _next_piece(day, target)
        self._active = (day, target)
        return target

    def _emit_syslog(self, line: str) -> None:
        """尽力转发到 syslog；失败只计数，不影响已经落盘的本地审计。"""
        if self._syslog is None:
            return
        try:
            with socket.socket(
                socket.AF_INET, socket.SOCK_DGRAM
            ) as sock:
                sock.sendto(line.encode("utf-8"), self._syslog)
        except OSError:
            inc(
                "agent_silent_failures_total",
                {"site": "audit_syslog"},
            )

    def _enqueue_webhook(self, line: str) -> None:
        """把一行审计投递到 webhook 的有界队列；队列满只计数，不阻塞写盘。"""
        if not self.webhook_url:
            return
        if self._webhook_queue is None:
            self._webhook_queue = queue.Queue(maxsize=1000)
            self._webhook_thread = threading.Thread(
                target=self._webhook_loop, daemon=True
            )
            self._webhook_thread.start()
        try:
            self._webhook_queue.put_nowait(line)
        except queue.Full:
            inc(
                "agent_silent_failures_total",
                {"site": "audit_webhook_drop"},
            )

    def _webhook_loop(self) -> None:
        """后台线程：串行消费 webhook 队列，消费失败由 `_deliver_webhook` 吞掉。"""
        while True:
            line = self._webhook_queue.get()  # type: ignore[union-attr]
            try:
                self._deliver_webhook(line)
            finally:
                self._webhook_queue.task_done()  # type: ignore[union-attr]

    def _deliver_webhook(self, line: str) -> None:
        """POST 一行审计到 SIEM webhook；任何异常都只计数，不阻断本地审计。"""
        headers = {"Content-Type": "application/json"}
        if self.webhook_token:
            headers["Authorization"] = f"Bearer {self.webhook_token}"
        request = urllib.request.Request(
            self.webhook_url,
            data=line.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                response.read(1)
        except Exception:  # noqa: BLE001 - SIEM 失败不阻断本地审计
            inc(
                "agent_silent_failures_total",
                {"site": "audit_webhook"},
            )

    def _writer_loop(self) -> None:
        """后台写线程：逐条落盘；首个异常被记住，由 `write`/`flush` 抛给调用方。"""
        assert self._write_queue is not None
        while True:
            record = self._write_queue.get()
            try:
                self._write_sync(record)
            except BaseException as exc:  # noqa: BLE001 - 记录错误，由 flush/write 抛出
                if self._write_error is None:
                    self._write_error = exc
                inc("agent_audit_write_failures_total")
            finally:
                with self._pending_cond:
                    self._pending = max(0, self._pending - 1)
                    self._pending_cond.notify_all()
                self._write_queue.task_done()

    def _raise_pending_error(self) -> None:
        """若后台写线程已出错则显式抛出，避免运行继续但审计已断链。"""
        error = self._write_error
        if error is not None:
            if isinstance(error, AuditError):
                raise error
            raise AuditError(f"审计异步写入失败：{error}") from error

    def flush(self, timeout: float = 5.0) -> None:
        """等待队列排空；异步写失败在这里显式抛出。"""
        if not self.async_write or self._write_queue is None:
            return
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._pending_cond:
            while self._pending > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AuditError("审计队列在超时内未排空")
                self._pending_cond.wait(timeout=min(remaining, 0.1))
        self._raise_pending_error()

    def write(self, record: AuditRecord) -> None:
        """写入一条审计记录；失败抛 `AuditError`，绝不静默丢弃。

        同步模式下直接落盘；异步模式下投递到有界队列。队列满或后台已出错时
        立即抛出，确保调用方（runtime）能把它转成 `RunFailed`。
        """
        if not self.enabled:
            return
        if not self.async_write:
            self._write_sync(record)
            return
        # 已经失败过就不再假装还能记：显式报出，避免运行继续但审计断链。
        self._raise_pending_error()
        assert self._write_queue is not None
        with self._pending_cond:
            self._pending += 1
        try:
            self._write_queue.put_nowait(record.model_copy())
        except queue.Full:
            with self._pending_cond:
                self._pending = max(0, self._pending - 1)
            inc("agent_audit_write_failures_total")
            raise AuditError(
                f"审计队列已满（容量 {self._write_queue.maxsize}），拒绝静默丢记录"
            ) from None

    def _write_sync(self, record: AuditRecord) -> None:
        """实际落盘：选片 → 脱敏 → 接链算哈希 → 追加并 fsync。

        选片与追加在同一文件锁内完成，避免多进程轮转判断交错；脱敏必须发生在
        计算哈希之前，保证写进链的内容与日志内容一致。
        """
        target: Path | None = None
        day = self._day()
        try:
            if not self._dir_ready:
                self.directory.mkdir(parents=True, exist_ok=True)
                self._dir_ready = True
            # 多个进程可能写同一个审计目录；按天串行化「选片 + 追加」，
            # 避免轮转判断与追加交错导致记录落进旧片或重复换片。
            with FileLock(self.directory / f"{day}.lock"):
                target = self._active_path()
                # 写盘前统一脱敏，再计算哈希；两者必须基于同一份内容。
                record.detail = redact_secrets(record.detail)
                if record.steps:
                    record.steps = [
                        redact_secrets(step) for step in record.steps
                    ]
                if record.task:
                    record.task = redact_secrets(record.task)
                prev_hash = _chain_head(target)
                record.prev_hash = prev_hash
                record.hash = record_hash(record, prev_hash)
                line = record.model_dump_json(exclude_none=True)
                with target.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                    # 审计是事实源：崩溃/断电前至少保证这一条已到磁盘，
                    # 不能只停留在 Python 的用户态缓冲里。
                    handle.flush()
                    os.fsync(handle.fileno())
            # SIEM 导出在文件锁外做；失败只计数，不影响本地审计。
            self._emit_syslog(line)
            self._enqueue_webhook(line)
        except OSError as exc:
            inc("agent_audit_write_failures_total")
            raise AuditError(f"审计日志写入失败（{target or self.path}）：{exc}") from exc


def _iter_tail_lines(
    path: Path, chunk_size: int = 64 * 1024
) -> Iterator[str]:
    """从文件尾部按块反向读出非空行（新的在前）。

    只解码完整的行；跨块被切断的半行会与更早的块拼接。无尾换行时最后
    一行在到达文件头后单独产出。这样大日志也只需读末尾几块。
    """
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        pos = handle.tell()
        buffer = b""
        while pos > 0:
            read = min(chunk_size, pos)
            pos -= read
            handle.seek(pos)
            buffer = handle.read(read) + buffer
            lines = buffer.split(b"\n")
            if pos > 0:
                buffer = lines[0]
                complete = lines[1:]
            else:
                buffer = b""
                complete = lines
            for raw in reversed(complete):
                text = raw.decode("utf-8", errors="replace").strip()
                if text:
                    yield text
        if buffer:
            text = buffer.decode("utf-8", errors="replace").strip()
            if text:
                yield text


def _parse_audit_line(
    line: str, thread_id: str | None
) -> AuditRecord | None:
    """解析一行并做可选 thread 过滤；坏行返回 None 而不是中断整个查询。"""
    try:
        record = AuditRecord.model_validate_json(line)
    except ValueError:
        return None
    if thread_id and record.thread_id != thread_id:
        return None
    return record


def read_records(
    path: str | Path,
    *,
    thread_id: str | None = None,
    limit: int = 50,
) -> list[AuditRecord]:
    """读取审计记录。

    损坏的行会被跳过而不是让整个查询失败 —— 日志是用来事后排查的，
    不能因为一行坏数据就读不出来。`limit > 0` 时从文件尾部反向读取，
    凑够结果即停，避免把大文件整个解析进内存。
    """
    file_path = Path(path)
    if not file_path.exists():
        return []

    if limit <= 0:
        records: list[AuditRecord] = []
        with file_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                record = _parse_audit_line(line.strip(), thread_id)
                if record is not None:
                    records.append(record)
        return records

    records = []
    for line in _iter_tail_lines(file_path):
        record = _parse_audit_line(line, thread_id)
        if record is None:
            continue
        records.append(record)
        if len(records) >= limit:
            break
    records.reverse()
    return records


def read_records_many(
    paths: list[Path], *, thread_id: str | None = None, limit: int = 50
) -> list[AuditRecord]:
    """按顺序读多个审计文件（如当天的轮转片段），合并后再取最近 limit 条。

    片段是同一天的、按片号升序传入，所以拼接即时间序。读取时按**逆序**
    处理片段：先读最新片段的尾部，凑够 limit 就停；更早的片段不会被解析。
    """
    if limit <= 0:
        records: list[AuditRecord] = []
        for path in paths:
            records.extend(
                read_records(path, thread_id=thread_id, limit=0)
            )
        return records

    records: list[AuditRecord] = []
    for path in reversed(paths):
        tail = read_records(path, thread_id=thread_id, limit=limit)
        records = tail + records
        if len(records) >= limit:
            break
    return records[-limit:]
