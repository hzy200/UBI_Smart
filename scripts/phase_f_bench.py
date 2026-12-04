"""Phase F：可复现的性能基线（不调用 LLM）。

    python scripts/phase_f_bench.py
    python scripts/phase_f_bench.py --mysql-url "mysql+pymysql://root:...@127.0.0.1:3306/coding_agent_test"

测量：
  1. ExecutionService 代理相对 backend 直调的开销；
  2. 控制面 SQLite/MySQL 的会话写入与审计索引耗时、库体积；
  3. A2 进程从启动到 /healthz 就绪（agent_state=ok）的耗时；
  4. A2 代理 SSE 的首事件延迟（fake A3，不发真实模型请求）；
  5. A2L typed RPC 的单次/分块读往返（Windows，TCP loopback）；
  6. WSL 常驻 shell 与逐命令 `wsl.exe` 的命令延迟；
  7. 快照写入耗时（1 KB / 100 KB / 1 MB）。

不设阈值；输出 JSON，便于版本间比较。长会话渲染需要浏览器，未纳入本脚本。
平台能力缺失时对应段落输出 skipped，不影响其余结果。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import secrets
import shlex
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from ubismart.control.store import ControlStore  # noqa: E402
from ubismart.execution.contracts import ExecutionRequest  # noqa: E402
from ubismart.execution.service import ExecutionService  # noqa: E402

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _stats(values: list[float]) -> dict:
    """把秒级样本汇总为 count/mean/p50/p95（毫秒）；空样本只返回 count。"""
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "mean_ms": round(sum(ordered) / len(ordered) * 1000, 3),
        "p50_ms": round(ordered[len(ordered) // 2] * 1000, 3),
        "p95_ms": round(
            ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))] * 1000,
            3,
        ),
    }


class _FakeBackend:
    """零成本执行后端替身，用于隔离 ExecutionService 代理自身开销。"""

    def capabilities(self) -> dict:
        """返回空能力表，模拟零能力后端。"""
        return {}

    def run(self, command: str, **kwargs) -> Any:
        """返回固定成功结果，不真正执行命令。"""
        return SimpleNamespace(
            command=command,
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_ms=0,
            ok=True,
            timed_out=False,
        )


def measure_execution_proxy(workdir: Path, rounds: int = 400) -> dict:
    """对比 backend 直调与经 ExecutionService 代理的往返耗时。"""
    workspace = workdir / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    backend = _FakeBackend()
    service = ExecutionService(
        backend, str(workspace), journal_path=workdir / "receipts.jsonl"
    )
    direct: list[float] = []
    proxied: list[float] = []
    for index in range(rounds):
        start = time.perf_counter()
        backend.run("true", cwd=str(workspace), timeout=5, capture_limit=0)
        direct.append(time.perf_counter() - start)

        start = time.perf_counter()
        service.execute(
            ExecutionRequest(
                op_id=f"bench-{index}",
                kind="run",
                run_id="bench",
                payload={"command": "true"},
                timeout_s=5,
            )
        )
        proxied.append(time.perf_counter() - start)
    return {
        "direct": _stats(direct),
        "proxied": _stats(proxied),
        "journal_bytes": (workdir / "receipts.jsonl").stat().st_size,
    }


def _db_bytes_sqlite(path: Path) -> int:
    """SQLite 库文件字节数；文件不存在返回 0。"""
    return path.stat().st_size if path.is_file() else 0


def _db_bytes_mysql(url: str) -> int:
    """从 information_schema 汇总 MySQL 库的数据+索引体积。"""
    from sqlalchemy import create_engine

    database = make_url(url).database
    engine = create_engine(url, future=True)
    try:
        with engine.connect() as connection:
            value = connection.execute(
                text(
                    "SELECT COALESCE(SUM(data_length + index_length), 0) "
                    "FROM information_schema.tables "
                    "WHERE table_schema = :name"
                ),
                {"name": database},
            ).scalar()
        return int(value or 0)
    finally:
        engine.dispose()


def measure_control_store(
    url: str, *, mysql: bool = False, rounds: int = 60
) -> dict:
    """测控制面会话写入与审计索引耗时，并记录库体积。"""
    store = ControlStore(url)
    sessions = [
        {"thread_id": f"bench-{index}", "title": "bench"}
        for index in range(10)
    ]
    from ubismart.control.write_guard import confirmed_writes

    writes: list[float] = []
    with confirmed_writes(
        actor="phase-f-bench", action="bench writes", source="cli"
    ):
        for index in range(rounds):
            sessions[0]["title"] = f"bench-{index}"
            start = time.perf_counter()
            store.save_sessions("bench", sessions, set())
            writes.append(time.perf_counter() - start)

        records = [
            {
                "hash": f"bench-hash-{index}",
                "tool": "shell_exec",
                "level": "L0",
                "decision": "auto",
                "ok": True,
            }
            for index in range(500)
        ]
        start = time.perf_counter()
        indexed = store.index_audit("bench", records)
        audit_s = time.perf_counter() - start
    size = _db_bytes_mysql(url) if mysql else _db_bytes_sqlite(
        Path(make_url(url).database or "")
    )
    store.close()
    return {
        "save_sessions": _stats(writes),
        "index_audit_500_ms": round(audit_s * 1000, 3),
        "indexed": indexed,
        "db_bytes": size,
    }


class _FakeA3Handler(BaseHTTPRequestHandler):
    """假 A3：提供 meta/healthz 并回放 4 帧 SSE，用于测 A2 代理首事件延迟。"""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        """响应 /v1/meta 与 /healthz，其余路径 404。"""
        if self.path == "/v1/meta":
            self._json(
                {
                    "service": "agent-server",
                    "version": "0.1.0",
                    "api_version": 1,
                    "execution_backend": "local",
                    "capabilities": {},
                }
            )
        elif self.path == "/healthz":
            self._json({"status": "ok"})
        else:
            self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        """回放 3 帧 token + 1 帧结束事件的 SSE。"""
        length = int(self.headers.get("content-length") or 0)
        if length:
            self.rfile.read(length)
        if self.path != "/v1/runs":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        for seq in range(1, 4):
            payload = {
                "type": "assistant_token",
                "node": "respond",
                "text": "x",
            }
            self.wfile.write(
                f"id: {seq}\ndata: {json.dumps(payload)}\n\n".encode()
            )
            self.wfile.flush()
        payload = {"type": "run_finished", "thread_id": "t", "answer": "ok"}
        self.wfile.write(
            f"id: 4\ndata: {json.dumps(payload)}\n\n".encode()
        )
        self.wfile.flush()
        self.close_connection = True

    def _json(self, payload: dict) -> None:
        """返回 JSON 响应并写入正文。"""
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        """静默访问日志，避免压测输出刷屏。"""
        return


def _load_smoke():
    """按文件路径加载 phase_d_smoke，复用其进程/端口辅助函数。"""
    path = ROOT / "scripts" / "phase_d_smoke.py"
    spec = importlib.util.spec_from_file_location("phase_d_smoke_bench", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_sse_once(base: str, token: str, thread_id: str) -> float:
    """发一次 /api/run，返回首个 `data:` 帧的到达耗时（秒）。"""
    body = json.dumps({"prompt": "bench", "thread_id": thread_id}).encode()
    request = urllib.request.Request(
        base + "/api/run",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    start = time.perf_counter()
    first: float | None = None
    with _OPENER.open(request, timeout=10) as response:
        while True:
            line = response.readline()
            if not line:
                break
            if line.startswith(b"data:"):
                first = time.perf_counter() - start
                break
        response.read()
    if first is None:
        raise RuntimeError("SSE 未返回 data 帧")
    return first


def measure_sse_proxy(workdir: Path, rounds: int = 20) -> dict:
    """启动 A2 + 假 A3，测 A2 代理 SSE 的首事件延迟与 A2 启动耗时。"""
    smoke = _load_smoke()
    fake = ThreadingHTTPServer(("127.0.0.1", 0), _FakeA3Handler)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    fake_port = int(fake.server_address[1])
    a2_port = smoke._free_ports(1)[0]
    token = secrets.token_urlsafe(16)
    env = smoke._clean_env()
    env.update(
        {
            "AGENT_INTERNAL_URL": f"http://127.0.0.1:{fake_port}",
            "AGENT_INTERNAL_TOKEN": "bench",
            "AGENT_CONTROL_DB_URL": (
                f"sqlite:///{(workdir / 'control.db').as_posix()}"
            ),
            "AGENT_CONTROL_DB_AUTO_CREATE": "true",
            "AGENT_AUDIT_DIR": str(workdir / "a2-audit"),
            "AGENT_WEB_DATA_ROOT": str(workdir / "web-data"),
            "AGENT_WSL_WORKSPACE": str(workdir / "ws"),
        }
    )
    startup_started = time.perf_counter()
    proc = smoke._start(
        [
            sys.executable,
            "-m",
            "ubismart.servers.control_server",
            "--host",
            "127.0.0.1",
            "--port",
            str(a2_port),
            "--token-stdin",
            "--desktop",
            "--log-level",
            "warning",
        ],
        env,
        workdir / "a2.log",
        token,
    )
    base = f"http://127.0.0.1:{a2_port}"
    first_events: list[float] = []
    try:
        smoke._wait(
            lambda: smoke._health(base).get("agent_state") == "ok",
            30,
            "A2 握手",
        )
        startup_s = time.perf_counter() - startup_started
        # 预热同一会话，排除首次建会话/写 SQLite 的冷启动成本。
        for _ in range(2):
            _run_sse_once(base, token, "bench-sse")
        for _ in range(rounds):
            first_events.append(_run_sse_once(base, token, "bench-sse"))
    finally:
        smoke._stop(proc)
        fake.shutdown()
        fake.server_close()
    return {
        # 单次样本：进程启动 + 导入 + 握手 + /healthz 就绪。
        "a2_startup": _stats([startup_s]),
        "first_event": _stats(first_events),
        "a2_to_fake_a3": True,
    }


def _timed(fn) -> float:
    """执行一次无参回调并返回耗时（秒）。"""
    started = time.perf_counter()
    fn()
    return time.perf_counter() - started


def _safe_measure(fn, *args, **kwargs) -> dict:
    """执行单个测量段；异常转成 error 字典，不中断其余基线。"""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 单段失败不影响其余基线
        return {"error": f"{type(exc).__name__}: {exc}"}


class _BrokerThread:
    """在后台事件循环里跑 A2L TCP server（自包含，不依赖测试代码）。"""

    def __init__(self, ops, journal) -> None:
        """保存 ops/journal，创建后台事件循环与线程。"""
        self.ops = ops
        self.journal = journal
        self.loop = asyncio.new_event_loop()
        self.port = 0
        self._ready = threading.Event()
        self._server = None
        self._active: list[Any] = []
        self._thread = threading.Thread(
            target=self._run, name="a2l-bench", daemon=True
        )

    def _run(self) -> None:
        """后台线程入口：启动 TCP server 后常驻事件循环。"""
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._start())
        self.loop.run_forever()

    async def _start(self) -> None:
        """启动 A2L TCP server 并登记就绪事件。"""
        from ubismart.host_broker.server import HostBrokerServer
        from ubismart.host_broker.transport import start_tcp_server

        async def handler(transport) -> None:
            """为每个连接创建 HostBrokerServer 并运行至结束。"""
            server = HostBrokerServer(
                transport,
                broker_id="b-bench",
                handler=self.ops.handle,
                journal=self.journal,
            )
            self._active.append(server)
            try:
                await server.run()
            finally:
                if server in self._active:
                    self._active.remove(server)

        self._server, self.port = await start_tcp_server(handler)
        self._ready.set()

    def start(self) -> None:
        """启动后台线程并等待 server 就绪，超时抛异常。"""
        self._thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("A2L bench server 未就绪")

    def stop(self) -> None:
        """关闭活动连接与 server，停止事件循环并回收线程。"""
        async def _stop() -> None:
            """关闭所有活动 server 与监听 socket。"""
            for server in list(self._active):
                await server.shutdown()
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()

        try:
            asyncio.run_coroutine_threadsafe(_stop(), self.loop).result(5)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(5)
            self.loop.close()


def measure_host_rpc(workdir: Path, rounds: int = 100) -> dict:
    """A2L typed RPC：单次读与 1 MB 分块读的往返延迟。"""
    if os.name != "nt":
        return {"skipped": "host broker bench requires Windows"}

    from ubismart.execution.host_file_access import (
        CHUNK_BYTES,
        HostFileAccess,
    )
    from ubismart.host_broker.op_journal import OpJournal
    from ubismart.host_broker.ops import HostReadOnlyOps
    from ubismart.host_broker.paths import HostPathPolicy
    from ubismart.host_broker.policy import GrantStore, HostPolicy
    from ubismart.host_broker.sync_client import SyncHostCaller
    from ubismart.host_broker.toolchain import ToolchainRegistry

    root = workdir / "project"
    root.mkdir(parents=True, exist_ok=True)
    small = "x" * 4096
    large = "y" * (1024 * 1024)
    (root / "small.txt").write_text(small, encoding="utf-8")
    (root / "large.txt").write_text(large, encoding="utf-8")

    grants = GrantStore()
    grant = grants.issue(scope=[str(root)], verbs=["read"])
    ops = HostReadOnlyOps(
        policy=HostPolicy(deny_roots=[], sensitive_roots=[]),
        path_policy=HostPathPolicy(),
        grants=grants,
        toolchains=ToolchainRegistry(),
        workspace_roots={"ws-bench": str(root)},
        broker_id="b-bench",
    )
    journal = OpJournal(workdir / "ops.sqlite3")
    broker = _BrokerThread(ops, journal)
    broker.start()
    caller = SyncHostCaller(
        f"tcp://127.0.0.1:{broker.port}",
        client_id="bench",
        heartbeat_s=0.5,
        request_timeout_s=30,
    )
    workspace = {
        "workspace_id": "ws-bench",
        "kind": "host",
        "root_handle": "h-bench",
    }
    try:
        caller.start()
        access = HostFileAccess(
            caller,
            workspace_id="ws-bench",
            root_handle="h-bench",
            grant_id=grant.grant_id,
        )

        def stat_call() -> None:
            """调用一次 host.stat RPC。"""
            caller.call(
                "host.stat",
                workspace=workspace,
                payload={"path": "small.txt"},
                grant_id=grant.grant_id,
            )

        def read_call() -> None:
            """调用一次 host.read_text RPC。"""
            caller.call(
                "host.read_text",
                workspace=workspace,
                payload={"path": "small.txt", "max_bytes": 8192},
                grant_id=grant.grant_id,
            )

        def read_tool() -> None:
            """经 HostFileAccess 读一次小文件。"""
            access.read_text("small.txt", max_bytes=8192)

        def read_large() -> None:
            """经 HostFileAccess 分块读 1 MB 大文件。"""
            access.read_bytes(
                "large.txt", max_bytes=2 * 1024 * 1024, use_cache=False
            )

        for fn in (stat_call, read_call, read_tool, read_large):
            fn()
            fn()

        return {
            "stat_rpc": _stats([_timed(stat_call) for _ in range(rounds)]),
            "read_text_rpc": _stats(
                [_timed(read_call) for _ in range(rounds)]
            ),
            "read_text_tool": _stats(
                [_timed(read_tool) for _ in range(rounds)]
            ),
            "read_bytes_1mb_tool": _stats(
                [_timed(read_large) for _ in range(max(1, rounds // 5))]
            ),
            "rpc_count": {
                "stat_rpc": 1,
                "read_text_rpc": 1,
                "read_text_tool": 2,
                "read_bytes_1mb_tool": 1
                + (len(large) + CHUNK_BYTES - 1) // CHUNK_BYTES,
            },
        }
    finally:
        caller.close()
        broker.stop()
        journal.close()


def measure_wsl_shell(rounds: int = 20) -> dict:
    """常驻 shell 与逐命令 `wsl.exe` 的延迟对比。"""
    from ubismart.config import Settings
    from ubismart.sandbox.wsl_exec import WslSandbox

    report: dict[str, Any] = {}
    for name, persistent in (("persistent", True), ("one_shot", False)):
        sandbox = WslSandbox(
            Settings(
                _env_file=None,
                wsl_workspace="/tmp",
                persistent_shell=persistent,
                persistent_shell_pool=4,
            )
        )
        try:
            probe = sandbox.run("true", cwd="/tmp", timeout=10)
            if not probe.ok:
                return {"skipped": f"WSL unavailable: {probe.render(200)}"}
            for _ in range(2):
                sandbox.run("true", cwd="/tmp", timeout=10)
            samples: list[float] = []
            last = probe
            for _ in range(max(1, rounds)):
                started = time.perf_counter()
                last = sandbox.run("true", cwd="/tmp", timeout=10)
                samples.append(time.perf_counter() - started)
                if not last.ok:
                    break
            report[name] = {
                **_stats(samples),
                "command_count": sandbox.command_count,
                "ok": bool(last.ok),
            }
        finally:
            sandbox.close()
    return report


def measure_snapshot_write(rounds: int = 5) -> dict:
    """快照留底与「留底 + 写目标」的耗时。"""
    from ubismart.config import Settings
    from ubismart.sandbox.fs import SandboxFs
    from ubismart.sandbox.snapshots import SnapshotStore
    from ubismart.sandbox.wsl_exec import WslSandbox

    root = f"/tmp/ubismart-bench-{os.getpid()}"
    manifest_root = Path(tempfile.mkdtemp(prefix="snapshot-manifest-"))
    sandbox = WslSandbox(
        Settings(
            _env_file=None,
            wsl_workspace="/tmp",
            persistent_shell=True,
        )
    )
    try:
        prep = sandbox.run(
            f"mkdir -p {shlex.quote(root)}", cwd="/tmp", timeout=10
        )
        if not prep.ok:
            return {"skipped": f"WSL unavailable: {prep.render(200)}"}

        fs = SandboxFs(sandbox, root)
        store = SnapshotStore(
            sandbox, fs, root, manifest_root=manifest_root
        )
        contents = {
            "1kb": "x" * 1024,
            "100kb": "x" * (100 * 1024),
            "1mb": "x" * (1024 * 1024),
        }
        fs.write_many(
            {f"{root}/{name}.txt": content for name, content in contents.items()}
        )
        # 预热一次，排除 realpath 与建目录的首次成本。
        store.save(f"{root}/1kb.txt", contents["1kb"])

        report: dict[str, Any] = {}
        for name, content in contents.items():
            report[f"save_{name}"] = _stats(
                [
                    _timed(
                        lambda c=content, n=name: store.save(
                            f"{root}/{n}.txt", c
                        )
                    )
                    for _ in range(max(1, rounds))
                ]
            )
        new_content = "y" * (1024 * 1024)
        report["write_with_snapshot_1mb"] = _stats(
            [
                _timed(
                    lambda: store.write_with_snapshot(
                        f"{root}/1mb.txt",
                        new_content,
                        contents["1mb"],
                        existed=True,
                    )
                )
                for _ in range(max(1, rounds))
            ]
        )
        return report
    finally:
        try:
            sandbox.run(
                f"rm -rf {shlex.quote(root)}", cwd="/tmp", timeout=10
            )
        except Exception:  # noqa: BLE001 - 清理失败不覆盖基线结果
            pass
        sandbox.close()
        shutil.rmtree(manifest_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    """运行全部测量段并输出 JSON 基线；失败返回 1。

    各段独立容错，单段错误只体现在结果里，不影响其他段。
    """
    parser = argparse.ArgumentParser(description="Phase F 性能基线")
    parser.add_argument("--mysql-url", default="")
    parser.add_argument("--rounds", type=int, default=400)
    parser.add_argument("--host-rounds", type=int, default=100)
    parser.add_argument("--wsl-rounds", type=int, default=20)
    parser.add_argument("--snapshot-rounds", type=int, default=5)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args(argv)

    tmp = Path(tempfile.mkdtemp(prefix="phase-f-bench-"))
    report: dict = {}
    try:
        report["execution_proxy"] = _safe_measure(
            measure_execution_proxy,
            tmp / "exec",
            rounds=max(20, args.rounds),
        )
        sqlite_url = f"sqlite:///{(tmp / 'control.db').as_posix()}"
        report["control_store_sqlite"] = _safe_measure(
            measure_control_store, sqlite_url
        )
        if args.mysql_url:
            database = make_url(args.mysql_url).database or ""
            if "test" not in database:
                raise RuntimeError("MySQL 库名必须包含 test")
            report["control_store_mysql"] = _safe_measure(
                measure_control_store, args.mysql_url, mysql=True
            )
        report["sse_proxy"] = _safe_measure(
            measure_sse_proxy, tmp / "sse"
        )
        report["host_rpc"] = _safe_measure(
            measure_host_rpc,
            tmp / "host",
            rounds=max(10, args.host_rounds),
        )
        report["wsl_shell"] = _safe_measure(
            measure_wsl_shell, rounds=max(5, args.wsl_rounds)
        )
        report["snapshot_write"] = _safe_measure(
            measure_snapshot_write,
            rounds=max(1, args.snapshot_rounds),
        )
    except Exception as exc:  # noqa: BLE001 - 基线脚本要可读
        print(
            json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}", **report},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)

    print(json.dumps({"ok": True, **report}, ensure_ascii=False, indent=2))
    if args.keep:
        print(f"临时目录：{tmp}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
