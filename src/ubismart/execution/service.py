"""ExecutionService：幂等执行、运行序号与请求/响应映射。

这是 A3→A4 的唯一执行入口，职责与边界：

- 按 `op_id` 去重：相同指纹命中回执、不同指纹抛冲突，绝不盲目重放；
- 按 run 单调分配执行 `seq`（与 Web SSE 的事件 `seq` 不是一回事）；
- 按 `target`/`workspace_kind` 路由到 sandbox 或 host 后端，冲突时拒绝；
- 把各类请求映射为后端调用，并把结果封装成 `ExecutionResult` 回执。

**不做审批、不做命令分级**：那是 A3 的职责；A4 只做路径/能力二次强制。
"""

from __future__ import annotations

import hashlib
import json
import threading
import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from ubismart.execution.contracts import (
    ExecutionBackend,
    ExecutionConflict,
    ExecutionError,
    ExecutionRequest,
    ExecutionResult,
    normalize_execution_target,
)
from ubismart.execution.host_ops import HOST_ORIGIN, host_run
from ubismart.sandbox.pathguard import ensure_inside
from ubismart.workspace.model import normalize_workspace_kind

DEFAULT_MAX_READ_BYTES = 1024 * 1024


@dataclass(slots=True)
class _JournalEntry:
    """回执日志中的一条记录：请求指纹 + 所属 run + 结果快照。"""

    request_hash: str
    run_id: str
    result: dict[str, Any]


def _close_handle(handle: IO[str]) -> None:
    """`weakref.finalize` 回调：尽力关闭常驻句柄，忽略已关闭等 OSError。"""
    try:
        handle.close()
    except OSError:
        pass


class ExecutionJournal:
    """按 op_id 去重的 JSONL 回执日志；同一工作区可跨进程复用。

    句柄常驻：每次 op 都 `open/write/close` 会在 Windows 上产生约 0.7ms
    的固定开销。这里在首次写入前打开一次 append 句柄，写入后仍立即
    `flush`，崩溃可见性与原先一致。
    """

    def __init__(self, path: Path) -> None:
        """加载已有 JSONL 回执到内存；文件不存在时从空开始。"""
        self.path = path
        self._entries: dict[str, _JournalEntry] = {}
        self._lock = threading.Lock()
        self._handle: IO[str] | None = None
        self._closed = False
        self._finalizer: Any = None
        self._load()

    def close(self) -> None:
        """关闭常驻句柄；可重复调用。"""
        with self._lock:
            self._closed = True
            if self._handle is None:
                return
            try:
                self._handle.flush()
            except OSError:
                pass
            self._finalizer()
            self._handle = None

    def _load(self) -> None:
        """读取历史回执；损坏行跳过，避免一行坏数据阻断整个服务启动。"""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for line in lines:
            try:
                row = json.loads(line)
                op_id = str(row["op_id"])
                result = dict(row["result"])
                self._entries[op_id] = _JournalEntry(
                    request_hash=str(row.get("request_hash") or ""),
                    run_id=str(row.get("run_id") or ""),
                    result=result,
                )
            except (KeyError, TypeError, ValueError):
                continue

    def get(self, op_id: str) -> _JournalEntry | None:
        """按 op_id 查询已落盘回执；不存在返回 None。"""
        with self._lock:
            return self._entries.get(op_id)

    def put(
        self,
        op_id: str,
        request_hash: str,
        result: ExecutionResult,
        run_id: str = "",
    ) -> None:
        """追加一条回执并立即 flush；已关闭后再写会抛 RuntimeError。

        内存表与文件在同一把锁内更新，保证并发调用看到一致的 op_id 集合。
        """
        row = {
            "op_id": op_id,
            "request_hash": request_hash,
            "run_id": str(run_id or ""),
            "result": result.to_dict(),
        }
        with self._lock:
            if self._closed:
                raise RuntimeError("ExecutionJournal 已关闭")
            if self._handle is None:
                # 首次写入才落文件，避免仅构造 ExecutionService 就产生空回执。
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._handle = self.path.open("a", encoding="utf-8")
                self._finalizer = weakref.finalize(
                    self, _close_handle, self._handle
                )
            handle = self._handle
            self._entries[op_id] = _JournalEntry(
                request_hash=request_hash,
                run_id=str(run_id or ""),
                result=result.to_dict(),
            )
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()

    def max_seq(self, run_id: str) -> int:
        """返回该 run 已记录的最大执行序号；无记录时为 0。

        进程重启后据此续接序号，避免 seq 从头开始导致回执乱序。
        """
        with self._lock:
            return max(
                (
                    int(entry.result.get("seq") or 0)
                    for entry in self._entries.values()
                    if entry.run_id == str(run_id or "")
                ),
                default=0,
            )


class ExecutionService:
    """L3 调用的唯一执行入口；不在这里做审批/命令分级。"""

    def __init__(
        self,
        backend: ExecutionBackend,
        workspace: str,
        *,
        targets: Mapping[str, ExecutionBackend] | None = None,
        workspace_kind: str = "sandbox",
        journal_path: str | Path | None = None,
    ) -> None:
        """绑定默认后端与可选的多 target 后端表。

        `backend` 是默认（通常为 sandbox）后端；`targets` 可按 `host`/`sandbox`
        覆盖。回执日志默认落在工作区 `.agent/execution/receipts.jsonl`。
        """
        self.backend = backend
        self.targets = dict(targets or {})
        self.workspace = str(workspace)
        self.workspace_kind = normalize_workspace_kind(workspace_kind)
        self.journal = ExecutionJournal(
            Path(journal_path)
            if journal_path
            else Path(self.workspace) / ".agent" / "execution" / "receipts.jsonl"
        )
        self._seq: dict[str, int] = {}
        self._seq_lock = threading.Lock()

    def capabilities(self) -> dict[str, Any]:
        """汇总默认后端能力、可用 target、工作区类型与回执路径。"""
        return {
            "service": "execution",
            "version": "1",
            **self.backend.capabilities(),
            "targets": sorted(self.targets),
            "workspace_kind": self.workspace_kind,
            "journal": str(self.journal.path),
        }

    def _backend_for(
        self, request: ExecutionRequest
    ) -> tuple[str, ExecutionBackend]:
        """解析实际执行目标并返回对应后端。

        `auto` 按 workspace_kind 解析；`host` 与 `sandbox` 冲突时抛
        `ExecutionError`，绝不静默改道（安全路由的硬约束）。
        """
        kind = normalize_workspace_kind(
            request.workspace_kind or self.workspace_kind
        )
        target = normalize_execution_target(request.target)
        if target == "auto":
            target = kind
        if target == "host" and kind != "host":
            raise ExecutionError(
                "TARGET_KIND_MISMATCH: target=host 但 workspace_kind=sandbox"
            )
        if target == "sandbox" and kind == "host":
            raise ExecutionError(
                "TARGET_KIND_MISMATCH: target=sandbox 但 workspace_kind=host"
            )
        backend = self.targets.get(target)
        if backend is None:
            if target == "sandbox":
                backend = self.backend
            else:
                raise ExecutionError(f"执行后端未配置：{target}")
        return target, backend

    def _next_seq(self, run_id: str) -> int:
        """分配该 run 的下一个执行序号；首次从回执日志的历史最大值续接。"""
        key = str(run_id or "")
        with self._seq_lock:
            if key not in self._seq:
                self._seq[key] = self.journal.max_seq(key)
            self._seq[key] += 1
            return self._seq[key]

    @staticmethod
    def _fingerprint(request: ExecutionRequest) -> str:
        """计算请求的稳定指纹（SHA-256），用于区分"重放"与"冲突复用"。

        只把非默认的路由字段纳入，保持与历史回执的指纹兼容；`default=str`
        让不可序列化的 payload 值退化为字符串而非直接失败。
        """
        fields: dict[str, Any] = {
            "kind": request.kind,
            "workspace_id": request.workspace_id,
            "payload": request.payload,
            "timeout_s": request.timeout_s,
            "capture_limit": request.capture_limit,
        }
        # 只把非默认路由字段计入，保持旧回执的指纹兼容。
        if request.workspace_kind != "sandbox":
            fields["workspace_kind"] = request.workspace_kind
        if request.target != "auto":
            fields["target"] = request.target
        if request.grant_id:
            fields["grant_id"] = request.grant_id
        raw = json.dumps(
            fields,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def run_raw(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        capture_limit: int | None = None,
    ) -> Any:
        """兼容旧工具的原始执行入口：走同一 L4 backend，不写契约回执。

        工具迁移到显式 op_id 前，用它保持 ExecResult 语义不变。
        """
        raw = getattr(self.backend, "run_raw", None)
        if callable(raw):
            return raw(
                command,
                cwd=cwd,
                timeout=timeout,
                capture_limit=capture_limit,
            )
        return self.backend.run(
            command,
            cwd=cwd or self.workspace,
            timeout=timeout if timeout is not None else 60.0,
            capture_limit=capture_limit or 0,
        )

    def host_run(
        self, command: str, *, kind: str, cwd: str
    ) -> Any:
        """宿主侧受控命令（RFC-0001 工作区导入）。

        只允许白名单 kind；调用方必须是宿主代码，不接受模型自由文本。
        """
        sandbox = getattr(self.backend, "sandbox", None)
        if sandbox is None:
            raise ExecutionError("当前执行后端不支持宿主侧操作")
        return host_run(
            sandbox, command, origin=HOST_ORIGIN, kind=kind, cwd=cwd
        )

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        """执行一次请求；相同 op_id + 相同指纹时返回重放回执。

        流程：校验必填项 → 计算指纹 → 查历史回执（命中则标记 replayed）→
        分配 seq → 分发到后端 → 写入回执。指纹不一致视为键冲突并抛
        `ExecutionConflict`，调用方应换新 op_id。
        """
        if not str(request.op_id or "").strip():
            raise ExecutionError("op_id 不能为空")
        if not str(request.kind or "").strip():
            raise ExecutionError("kind 不能为空")
        fingerprint = self._fingerprint(request)
        known = self.journal.get(request.op_id)
        if known is not None:
            if known.request_hash != fingerprint:
                raise ExecutionConflict(
                    f"op_id {request.op_id!r} 已用于不同请求"
                )
            result = ExecutionResult.from_dict(known.result)
            result.replayed = True
            return result

        seq = self._next_seq(request.run_id)
        result = self._dispatch(request, seq)
        result.receipt_id = (
            f"{request.run_id or 'run'}:{request.op_id}"
        )
        self.journal.put(
            request.op_id, fingerprint, result, request.run_id
        )
        return result

    def _dispatch(
        self, request: ExecutionRequest, seq: int
    ) -> ExecutionResult:
        """按 kind 把请求分派到后端并封装回执。

        未识别的 kind 返回 `unsupported`；执行异常被捕获为 `status=error`
        回执而非上抛（`ExecutionConflict` 例外，它代表键冲突需调用方处理）。
        """
        kind = request.kind
        payload = dict(request.payload or {})
        base = ExecutionResult(
            op_id=request.op_id,
            seq=seq,
            kind=kind,
            status="error",
        )
        try:
            target, backend = self._backend_for(request)
            base.data["target"] = target
            if kind == "run":
                command = str(payload.get("command") or "")
                if not command.strip():
                    raise ExecutionError("command 不能为空")
                cwd = str(payload.get("cwd") or self.workspace)
                # 仅对绝对路径做沙箱内校验；相对 cwd 由后端按工作区解析。
                if self.workspace.startswith("/") and cwd.startswith("/"):
                    cwd = ensure_inside(
                        cwd, self.workspace, cwd=self.workspace
                    )
                raw = backend.run(
                    command,
                    cwd=cwd,
                    timeout=(
                        float(payload["timeout_s"])
                        if payload.get("timeout_s") is not None
                        else request.timeout_s
                    ),
                    capture_limit=int(
                        payload.get(
                            "capture_limit", request.capture_limit
                        )
                    ),
                )
                base.exit_code = int(raw.exit_code)
                base.stdout = raw.stdout
                base.stderr = raw.stderr
                base.duration_ms = int(raw.duration_ms)
                if getattr(raw, "timed_out", False):
                    base.status = "timeout"
                elif raw.ok:
                    base.status = "ok"
                else:
                    base.status = "failed"
                return base

            if kind == "read_file":
                path = str(payload.get("path") or "")
                if not path:
                    raise ExecutionError("path 不能为空")
                base.data = {
                    "target": target,
                    "content": backend.read_text(
                        path,
                        max_bytes=int(
                            payload.get(
                                "max_bytes", DEFAULT_MAX_READ_BYTES
                            )
                        ),
                    ),
                }
                base.status = "ok"
                return base

            if kind == "write_file":
                path = str(payload.get("path") or "")
                if not path:
                    raise ExecutionError("path 不能为空")
                content = str(payload.get("content") or "")
                written = backend.write_bytes(
                    path, content.encode("utf-8")
                )
                base.data = {"target": target, "bytes": written}
                base.status = "ok"
                return base

            if kind == "list_dir":
                path = str(payload.get("path") or "")
                entries = backend.list_dir(
                    path,
                    max_depth=int(payload.get("max_depth", 1)),
                    limit=int(payload.get("limit", 200)),
                )
                base.data = {
                    "target": target,
                    "entries": [
                        {"kind": entry[0], "path": entry[1]}
                        for entry in entries
                    ]
                }
                base.status = "ok"
                return base

            if kind == "stat":
                path = str(payload.get("path") or "")
                base.data = {"target": target, **dict(backend.stat(path))}
                base.status = "ok"
                return base

            if kind == "git":
                args = payload.get("args")
                if not isinstance(args, list) or not args:
                    raise ExecutionError("git args 必须是非空数组")
                raw = backend.git(
                    [str(arg) for arg in args],
                    cwd=(
                        str(payload.get("cwd"))
                        if payload.get("cwd")
                        else None
                    ),
                )
                base.exit_code = int(raw.exit_code)
                base.stdout = raw.stdout
                base.stderr = raw.stderr
                base.duration_ms = int(raw.duration_ms)
                base.status = "ok" if raw.ok else "failed"
                return base

            if kind == "snapshot":
                path = str(payload.get("path") or "")
                if not path:
                    raise ExecutionError("path 不能为空")
                info = dict(backend.stat(path))
                existed = bool(info.get("exists")) and bool(
                    info.get("is_file")
                )
                content = (
                    backend.read_text(
                        path, max_bytes=DEFAULT_MAX_READ_BYTES
                    )
                    if existed
                    else ""
                )
                snapshot_id = backend.snapshot(
                    path, content, existed=existed
                )
                base.data = {"target": target, "snapshot_id": snapshot_id}
                base.snapshot_ids = [snapshot_id]
                base.status = "ok"
                return base

            if kind == "restore":
                snapshot_id = str(payload.get("snapshot_id") or "")
                if not snapshot_id:
                    raise ExecutionError("snapshot_id 不能为空")
                base.data = {
                    "target": target,
                    **dict(
                        backend.restore(
                            snapshot_id,
                            str(payload.get("path") or "") or None,
                        )
                    ),
                }
                base.status = "ok"
                return base

            if kind == "patch_apply":
                patch_path = str(payload.get("patch_path") or "")
                if not patch_path:
                    raise ExecutionError("patch_path 不能为空")
                raw = backend.apply_patch(
                    patch_path,
                    root=str(payload.get("root") or self.workspace),
                    check=bool(payload.get("check", False)),
                )
                base.exit_code = int(raw.exit_code)
                base.stdout = raw.stdout
                base.stderr = raw.stderr
                base.duration_ms = int(raw.duration_ms)
                base.status = "ok" if raw.ok else "failed"
                base.data = {
                    "patch": patch_path,
                    "check": bool(payload.get("check", False)),
                }
                return base

            if kind in {"worktree_create", "worktree_remove"}:
                raw = backend.worktree(
                    "create" if kind == "worktree_create" else "remove",
                    path=str(payload.get("path") or ""),
                    branch=str(payload.get("branch") or ""),
                    base=str(payload.get("base") or "HEAD"),
                )
                base.exit_code = int(raw.exit_code)
                base.stdout = raw.stdout
                base.stderr = raw.stderr
                base.duration_ms = int(raw.duration_ms)
                base.status = "ok" if raw.ok else "failed"
                return base

            base.status = "unsupported"
            base.error = f"执行契约尚未支持 kind={kind!r}"
        except ExecutionConflict:
            raise
        except Exception as exc:  # noqa: BLE001 - 失败要作为回执返回
            base.status = "error"
            base.error = f"{type(exc).__name__}: {exc}"
            return base
        else:
            return base

    def record_terminal(
        self,
        request: ExecutionRequest,
        status: str,
        *,
        error: str = "",
    ) -> ExecutionResult:
        """记录没有正常回执的终态（unknown/cancelled）。

        用于工具在返回前被中断：结果不可知时写 `unknown`，明确取消写
        `cancelled`；后续同 op_id 请求命中该回执，不会被自动重放。
        """
        if status not in {"unknown", "cancelled"}:
            raise ExecutionError(f"非法终态：{status}")
        fingerprint = self._fingerprint(request)
        known = self.journal.get(request.op_id)
        if known is not None:
            if known.request_hash != fingerprint:
                raise ExecutionConflict(
                    f"op_id {request.op_id!r} 已用于不同请求"
                )
            result = ExecutionResult.from_dict(known.result)
            result.replayed = True
            return result
        seq = self._next_seq(request.run_id)
        result = ExecutionResult(
            op_id=request.op_id,
            seq=seq,
            kind=request.kind,
            status=status,
            error=error,
            receipt_id=f"{request.run_id or 'run'}:{request.op_id}",
        )
        self.journal.put(
            request.op_id, fingerprint, result, request.run_id
        )
        return result

    def record_unknown(
        self, request: ExecutionRequest, *, error: str = ""
    ) -> ExecutionResult:
        """记录"结果未知"终态：防止后续同 op_id 请求盲目重放副作用。"""
        return self.record_terminal(request, "unknown", error=error)

    def record_cancelled(
        self, request: ExecutionRequest, *, error: str = ""
    ) -> ExecutionResult:
        """记录"已取消"终态。"""
        return self.record_terminal(request, "cancelled", error=error)

    def close(self) -> None:
        """关闭回执日志与所有唯一后端；重复后端按 id 去重只关一次。"""
        self.journal.close()
        seen: set[int] = set()
        for backend in (self.backend, *self.targets.values()):
            if id(backend) in seen:
                continue
            seen.add(id(backend))
            close = getattr(backend, "close", None)
            if callable(close):
                close()
