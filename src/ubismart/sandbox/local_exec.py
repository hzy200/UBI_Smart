"""Linux 本地执行后端。

Phase 0：当 Agent Server 直接运行在 WSL/Linux 内时，不再为每条命令启动
`wsl.exe`，而是直接启动 `bash -l -s`。接口与 `WslSandbox` 保持一致，
便于 `SandboxFs`、工具层和快照层复用。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from typing import TypeVar, cast

from ubismart.config import Settings, get_settings
from ubismart.platform.concurrency import SyncLeasePool
from ubismart.sandbox.limits import (
    TIMEOUT_EXIT_CODE,
    ResourceLimits,
    wrap_with_limits,
)
from ubismart.sandbox.pathguard import normalize_root
from ubismart.sandbox.wsl_exec import (
    OUTER_TIMEOUT_GRACE,
    ExecResult,
    build_bwrap_script,
)

_T = TypeVar("_T")


class LocalExecError(RuntimeError):
    """本地执行失败。"""


def _truncate(text: str, limit: int) -> str:
    """按字符上限做 head+tail 截断；`limit<=0` 表示不限制。"""
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    return f"{text[:head]}\n...<省略 {len(text) - limit} 字符>...\n{text[-tail:]}"


class LocalLinuxSandbox:
    """在 Linux 内直接执行 bash 的沙箱后端。

    与 `WslSandbox` 保持同一接口，省掉每条命令一次 `wsl.exe` 启动。
    安全语义不变：命令以 `bash -l -s` 从 stdin 读脚本，环境用最小集合，
    `AGENT_SHELL_SANDBOX=bwrap` 时不可用就**拒绝执行**，绝不静默降级。
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        slots: SyncLeasePool | None = None,
    ) -> None:
        """初始化槽位、探测缓存与在飞进程集合。

        `slots` 由 runtime 注入时是共享 governor；否则按配置自建。
        """
        self.settings = settings or get_settings()
        self._slots = slots or SyncLeasePool(
            "local",
            int(getattr(self.settings, "sandbox_max_concurrent_commands", 0) or 0),
            reserve=int(
                getattr(self.settings, "concurrency_wsl_reserve", 1) or 0
            ),
        )
        self._probe_cache: dict[str, object] = {}
        self._probe_lock = threading.Lock()
        self._bind_lock = threading.Lock()
        self._extra_binds: set[str] = set()
        self._stats_lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._active_procs: set[subprocess.Popen] = set()
        self._command_count = 0
        self._bwrap_ok: bool | None = None
        self._home = os.path.expanduser("~")

    @property
    def command_count(self) -> int:
        """本实例启动过多少次 bash（评测/调试统计）。"""
        with self._stats_lock:
            return self._command_count

    def _bump_command_count(self) -> None:
        """在锁内把本实例的 bash 启动计数加一。"""
        with self._stats_lock:
            self._command_count += 1

    def close(self) -> None:
        """本地后端没有常驻会话，无需清理；保留接口供调用方统一调用。"""
        return

    def circuit_state(self) -> str:
        """本地执行没有 WSL 传输层，熔断器恒为 closed。"""
        return "closed"

    def health(self, *, force: bool = False) -> bool:
        """本地后端始终可用；`force` 仅为与 WSL 接口保持一致。"""
        return True

    def cached_probe(self, key: str, producer: Callable[[], _T]) -> _T:
        """缓存一次探测结果，避免并发工具重复执行 `producer`。"""
        with self._probe_lock:
            if key not in self._probe_cache:
                self._probe_cache[key] = producer()
            return cast(_T, self._probe_cache[key])

    def forget_probe(self, key: str) -> None:
        """丢弃一条探测缓存，使下一次访问重新计算。"""
        with self._probe_lock:
            self._probe_cache.pop(key, None)

    def home(self) -> str:
        """当前进程的 `$HOME`（缓存后只算一次）。"""
        return self.cached_probe("home", lambda: self._home)

    def add_extra_bind(self, path: str) -> None:
        """把仓库外的宿主管理路径加入 bwrap 可写绑定。

        非法路径静默忽略：这是附加能力，不应因为一个坏配置阻断主流程；
        off 模式下该集合不生效。
        """
        try:
            normalized = normalize_root(path)
        except Exception:  # noqa: BLE001 - 非法路径不加入绑定
            return
        with self._bind_lock:
            self._extra_binds.add(normalized)

    def ensure_directory(self, path: str) -> None:
        """在本机创建目录（含父目录），用于宿主初始化的状态目录。"""
        normalized = normalize_root(path)
        os.makedirs(normalized, exist_ok=True)

    def bwrap_available(self) -> bool:
        """本机是否找到 `bwrap` 可执行文件（结果缓存）。

        只探 PATH，不验证 user namespace 是否被禁用；真正执行失败会由
        `run` 的 fail-closed 分支报告。
        """
        if self._bwrap_ok is None:
            self._bwrap_ok = shutil.which("bwrap") is not None
        return self._bwrap_ok

    @property
    def limits(self) -> ResourceLimits:
        """从 settings 组装内层 `ulimit` 上限；0 表示该项不限制。"""
        settings = self.settings
        return ResourceLimits(
            cpu_seconds=settings.shell_cpu_seconds,
            memory_mb=settings.shell_memory_mb,
            max_file_mb=settings.shell_max_file_mb,
            max_processes=settings.shell_max_processes,
        )

    @property
    def capture_limit(self) -> int:
        """单路 stdout/stderr 捕获上限；0 表示不限制。"""
        return max(0, int(getattr(self.settings, "max_capture_bytes", 0) or 0))

    def _env(self) -> dict[str, str]:
        """构造最小执行环境：固定 PATH/LANG/TERM，只放行显式白名单变量。"""
        env = {
            "HOME": self._home,
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TERM": "dumb",
        }
        # 与 WSL 后端一样，只放行显式配置的非敏感构建变量。
        for raw in str(self.settings.shell_env_allowlist or "").split(","):
            name = raw.strip()
            if not name or not name.replace("_", "").isalnum():
                continue
            if any(
                token in name.upper()
                for token in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
            ):
                continue
            if name in os.environ:
                env[name] = os.environ[name]
        return env

    def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: int | None = None,
        capture_limit: int | None = None,
    ) -> ExecResult:
        """在本机执行一条 bash 命令并返回结构化结果。

        - 脚本经 stdin 交给 `bash -l -s`，不拼接 argv，避免引号二次解释；
        - `timeout` 缺省取 `shell_timeout`，内层再套 `timeout` + `ulimit`；
        - `capture_limit` 只用于用户命令；内部协议的 stdout 截断会破坏数据；
        - `AGENT_SHELL_SANDBOX=bwrap` 且 bwrap 不可用时抛
          `LocalExecError`，**不降级**到无隔离执行。
        """
        wall = timeout if timeout is not None else self.settings.shell_timeout
        limit = 0 if capture_limit is None else max(0, int(capture_limit))
        workdir = cwd or self.settings.wsl_workspace or self.home()

        if self.settings.shell_sandbox == "bwrap":
            if not self.bwrap_available():
                raise LocalExecError(
                    "AGENT_SHELL_SANDBOX=bwrap，但本地 bubblewrap 不可用"
                )
            with self._bind_lock:
                extra_binds = tuple(sorted(self._extra_binds))
            body = build_bwrap_script(
                command,
                workdir=workdir,
                workspace=self.settings.wsl_workspace,
                network=self.settings.shell_network,
                extra_binds=extra_binds,
            )
            popen_cwd = None
        else:
            body = command
            popen_cwd = workdir

        script = wrap_with_limits(
            body, limits=self.limits, wall_seconds=wall
        )
        self._bump_command_count()
        started = time.perf_counter()
        # 槽位获取也有超时：本地并发饱和时不能把工具线程无限拖住。
        lease_timeout = (wall or 60) + OUTER_TIMEOUT_GRACE
        with self._slots.lease(timeout=lease_timeout):
            try:
                proc = subprocess.Popen(
                    ["/bin/bash", "-l", "-s"],
                    cwd=popen_cwd,
                    env=self._env(),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except OSError as exc:
                raise LocalExecError(f"无法启动本地 bash：{exc}") from exc
            timed_out = False
            with self._active_lock:
                self._active_procs.add(proc)
            try:
                try:
                    stdout_b, stderr_b = proc.communicate(
                        script.encode("utf-8"),
                        timeout=(wall or 60) + OUTER_TIMEOUT_GRACE,
                    )
                except subprocess.TimeoutExpired:
                    timed_out = True
                    proc.kill()
                    stdout_b, stderr_b = proc.communicate()
            finally:
                with self._active_lock:
                    self._active_procs.discard(proc)
        duration_ms = int((time.perf_counter() - started) * 1000)
        stdout = _truncate(stdout_b.decode("utf-8", "replace"), limit)
        stderr = _truncate(stderr_b.decode("utf-8", "replace"), limit)
        return ExecResult(
            command=command,
            exit_code=TIMEOUT_EXIT_CODE if timed_out else proc.returncode,
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
            timed_out=timed_out,
        )

    def cancel_active(self) -> int:
        """终止当前在飞的本机 bash 进程（best-effort）。"""
        killed = 0
        with self._active_lock:
            procs = list(self._active_procs)
            self._active_procs.clear()
        for proc in procs:
            try:
                proc.kill()
                killed += 1
            except OSError:
                continue
        return killed
