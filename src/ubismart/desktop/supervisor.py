"""Windows 桌面侧的双进程 Supervisor（Phase D2）。

A3（Agent Server）跑在 WSL 里，A2（控制面）跑在 Windows 本机；两者只通过
loopback + 短期内部 token 通信。checkpoint、工具、沙箱全部留在 WSL。

端口固定，便于 A2 的 `AGENT_INTERNAL_URL` 在 A3 重启后仍有效；token 每次
启动随机生成，仅保存在 supervisor 内存并复用给重启后的进程。
"""

from __future__ import annotations

import json
import logging
import os
import queue
import secrets
import socket
import subprocess
import sys
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from ubismart.desktop.config import LauncherConfig
from ubismart.desktop.http import local_open, wait_health
from ubismart.desktop.wsl import ensure_dir, home

_LOG = logging.getLogger("ubismart.desktop")

DEFAULT_AGENT_PORT = 8790
DEFAULT_CONTROL_PORT = 8780
DEFAULT_HOST_BROKER_PORT = 8791


@dataclass
class HostBrokerProc:
    """A2L（宿主能力代理）子进程句柄；随客户端生命周期运行。"""

    proc: subprocess.Popen
    port: int
    log_path: Path

    def stop(self, *, timeout: float = 10.0) -> None:
        """结束 A2L 进程（先等待，超时再 terminate/kill）。"""
        _stop_proc(self.proc, timeout=timeout)


@dataclass
class AgentServer:
    """WSL 内 A3（Agent Server）子进程句柄。"""

    proc: subprocess.Popen
    token: str
    port: int
    log_path: Path

    def stop(self, *, timeout: float = 10.0) -> None:
        """先请求取消全部运行并优雅关闭，再兜底结束进程。"""
        _post(self.port, self.token, "/v1/cancel_all")
        _post(self.port, self.token, "/v1/shutdown")
        _stop_proc(self.proc, timeout=timeout)


@dataclass
class ControlServer:
    """Windows 本机 A2（控制面）子进程句柄。"""

    proc: subprocess.Popen
    token: str
    port: int
    log_path: Path
    # 账号登录模式下页面不能带静态 token，否则前端会跳过登录页。
    include_token_in_url: bool = True

    @property
    def url(self) -> str:
        """窗口加载地址；账号登录模式下不带静态 token。"""
        base = f"http://127.0.0.1:{self.port}/"
        if not self.include_token_in_url:
            return base
        return f"{base}#token={self.token}"

    def stop(self, *, timeout: float = 10.0) -> None:
        """先请求取消全部运行并关闭服务，再兜底结束进程。"""
        for path in ("/api/desktop/cancel_all", "/api/desktop/shutdown"):
            _post(self.port, self.token, path)
        _stop_proc(self.proc, timeout=timeout)


def _post(port: int, token: str, path: str) -> None:
    """向本机某端口发带 Bearer 的 POST；目标可能已退出，异常一律吞掉。"""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with local_open(request, 2.5) as response:
            response.read()
    except Exception:  # noqa: BLE001 - 服务可能已经停止
        pass


def _stop_proc(proc: subprocess.Popen, *, timeout: float) -> None:
    """先等待进程自然退出，超时后 terminate，再超时则 kill。"""
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    else:
        return
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()


def _env_port(name: str, default: int) -> int:
    """从环境变量读端口；非法或越界（非 1–65535）时回退默认值。"""
    try:
        value = int(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if 0 < value < 65536 else default


def resolve_agent_port() -> int:
    """Agent 端口；桌面启动器需要提前知道以便并行启动控制面。"""
    return _env_port("AGENT_DESKTOP_AGENT_PORT", DEFAULT_AGENT_PORT)


def _port_available(port: int) -> bool:
    """尝试 bind 127.0.0.1 指定端口以判断是否空闲。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _control_prefix() -> list[str]:
    """打包后优先用随包分发的 UBISmartControl.exe，开发模式用 -m。

    便携版把控制面放在 `control/` 子目录（onedir 需要自己的 `_internal`），
    因此同时接受同目录与 `control/` 两种布局。
    """
    base = Path(sys.executable).resolve().parent
    for exe in (
        base / "UBISmartControl.exe",
        base / "control" / "UBISmartControl.exe",
    ):
        if exe.is_file():
            return [str(exe)]
    return [sys.executable, "-m", "ubismart.servers.control_server"]


_WORKSPACE_ENV_KEYS = (
    "AGENT_WORKSPACE_REGISTRY",
    "AGENT_WORKSPACE_ROOT",
    "AGENT_WORKSPACE_ARCHIVE_ROOT",
    "AGENT_WORKSPACE_REVISIONS_KEEP",
    "AGENT_WORKSPACE_IMPORT_MODE",
    "AGENT_WORKSPACE_SCAN_PROVIDER",
    "AGENT_WORKSPACE_MOUNT_ROOTS",
    "AGENT_ALLOW_GIT_CLONE",
    "AGENT_WORKSPACE_JOB_RETENTION_DAYS",
    "AGENT_INTERNAL_HMAC_KEY",
)

_WORKSPACE_TRUTHY = {"1", "true", "yes", "on"}


def _truthy(value: str | None) -> bool:
    """把常见的真值字符串（1/true/yes/on）判为 True。"""
    return str(value or "").strip().lower() in _WORKSPACE_TRUTHY


def _agent_env(config: LauncherConfig) -> dict[str, str]:
    """构造注入到 WSL 内 A3 的环境变量。

    Windows 侧的 `AGENT_WORKSPACE_*` 不会自动进入 WSL，这里显式透传；开启
    工作区注册表时补默认根与导入方式，开启 A2L 时补监听地址/端口。
    """
    wsl_home = home(config.distro)
    data_root = f"{wsl_home}/.coding-agent"
    env = {
        "AGENT_AUDIT_DIR": f"{data_root}/audit",
        "AGENT_CHECKPOINT_PATH": f"{data_root}/checkpoints.sqlite",
        "AGENT_STEERING_DIR": f"{data_root}/steering",
        "AGENT_EXECUTION_BACKEND": "local",
        "PYTHONIOENCODING": "utf-8",
    }
    # Windows 侧的 AGENT_WORKSPACE_* 不会自动进入 WSL；显式透传。
    for key in _WORKSPACE_ENV_KEYS:
        value = os.environ.get(key, "").strip()
        if value:
            env[key] = value
    if _truthy(os.environ.get("AGENT_WORKSPACE_REGISTRY")):
        # 默认根必须与 A2 记录的是同一套 WSL 路径。
        # 旧会话的工作区是 <home>/agent-ws；新会话在其 users/ 下。
        # 用父目录作为允许根，历史会话仍可打开并继续运行。
        env.setdefault("AGENT_WORKSPACE_ROOT", f"{wsl_home}/agent-ws")
        env.setdefault("AGENT_WORKSPACE_MOUNT_ROOTS", "/mnt/")
        env.setdefault("AGENT_WORKSPACE_IMPORT_MODE", "copy")
    if _truthy(os.environ.get("AGENT_HOST_BROKER_ENABLED")):
        env["AGENT_HOST_BROKER_ENABLED"] = "1"
        env["AGENT_HOST_BROKER_LISTEN_HOST"] = os.environ.get(
            "AGENT_HOST_BROKER_LISTEN_HOST", "127.0.0.1"
        )
        env["AGENT_HOST_BROKER_LISTEN_PORT"] = os.environ.get(
            "AGENT_HOST_BROKER_LISTEN_PORT",
            str(DEFAULT_HOST_BROKER_PORT),
        )
    return env


def build_command(
    config: LauncherConfig, *, port: int = 0
) -> list[str]:
    """WSL 内 A3（Agent Server）的启动命令。"""
    env = _agent_env(config)
    return [
        "wsl.exe",
        "-d",
        config.distro,
        "--cd",
        config.workspace,
        "--",
        "env",
        *[f"{key}={value}" for key, value in env.items()],
        config.python,
        "-m",
        "ubismart.servers.agent_server",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--token-stdin",
        "--log-level",
        "warning",
    ]


def _has_migrate_target(config: LauncherConfig) -> bool:
    """只有存在 migrator URL（或 SQLite 开发库）时才自动迁移。"""
    if os.environ.get("AGENT_CONTROL_DB_MIGRATE_URL", "").strip():
        return True
    db = (
        str(config.control_db_url or "").strip()
        or os.environ.get("AGENT_CONTROL_DB_URL", "").strip()
    )
    return db.startswith("sqlite")


def build_control_command(
    config: LauncherConfig, *, port: int = 0
) -> list[str]:
    """Windows 本机 A2（控制面）的启动命令。"""
    command = [
        *_control_prefix(),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--token-stdin",
        "--desktop",
        "--log-level",
        "warning",
    ]
    if _has_migrate_target(config):
        command.append("--migrate")
    if config.allow_write:
        command.append("--write")
    return command


def _clean_line(line: str) -> str:
    """清洗 wsl.exe 偶发混入的 UTF-16LE 输出。

    配置 localhost 代理时，wsl.exe 会用 UTF-16LE 打印告警；按 UTF-8 读入
    后每个字符间夹着 NUL，握手 JSON 会解析失败。用 surrogateescape 保留
    原始字节，确认是 UTF-16LE 后重新解码。
    """
    if "\x00" not in line:
        return line
    raw = line.encode("utf-8", "surrogateescape")
    if len(raw) >= 2 and raw[1::2].count(0) > len(raw) // 4:
        return raw.decode("utf-16-le", "replace")
    return line.replace("\x00", "")


def _spawn(
    command: list[str],
    *,
    token: str,
    event: str,
    port: int,
    log_path: Path,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> subprocess.Popen:
    """启动子进程、经 stdin 递交 token，并等待指定握手事件。

    Args:
        command: 完整 argv 列表（不经 shell）。
        token: 令牌，作为首行写入子进程 stdin 后立即关闭 stdin。
        event: 期望的握手事件名（子进程打印的 JSON 行中的 `event`）。
        port: 预期端口；握手未给出端口时用它。
        log_path: 子进程输出追加写入的日志文件。
        env: 子进程环境；None 时复制当前环境。
        timeout: 等待握手的超时（秒）。

    Returns:
        已通过健康检查的子进程。

    Raises:
        RuntimeError: 握手超时/未返回或健康检查失败。A3 启动失败时会先尝试
            优雅关闭，避免只杀掉 wsl.exe 而 WSL 内进程仍占着端口。
    """
    log_handle = log_path.open("a", encoding="utf-8")
    creationflags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    )
    if env is None:
        env = dict(os.environ)
    if Path(command[0]).name.lower() in {"wsl.exe", "wsl"}:
        # 显式要求 UTF-8，避免 WSL 按控制台代码页输出 UTF-16LE。
        env.setdefault("WSL_UTF8", "1")
    proc = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        bufsize=1,
        creationflags=creationflags,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(token + "\n")
    proc.stdin.flush()
    proc.stdin.close()

    handshake: queue.Queue[dict | Exception] = queue.Queue()
    tail: list[str] = []

    def reader() -> None:
        """持续读取子进程输出，写入日志与尾部缓冲，并把首个匹配事件送入握手队列。"""
        handshake_sent = False
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = _clean_line(raw)
            log_handle.write(line)
            log_handle.flush()
            tail.append(line.rstrip())
            del tail[:-30]
            if not handshake_sent:
                try:
                    payload = json.loads(line)
                except ValueError:
                    payload = {}
                if payload.get("event") == event:
                    handshake.put(payload)
                    handshake_sent = True
                    continue
        if not handshake_sent:
            handshake.put(RuntimeError(f"{event} 未返回握手"))
        handshake.put(RuntimeError("server 已退出"))
        log_handle.close()

    threading.Thread(target=reader, name=f"{event}-log", daemon=True).start()
    try:
        payload = handshake.get(timeout=timeout)
        if isinstance(payload, Exception):
            raise payload
        actual = int(payload.get("port") or port)
        wait_health(f"http://127.0.0.1:{actual}/healthz", timeout_s=30)
    except Exception:
        if event == "coding_agent_agent_server":
            # 只杀 Windows 侧 wsl.exe 不会结束 WSL 内的 Agent，残留进程会
            # 一直占着端口，让下一次启动在 bind 阶段失败。先优雅停掉。
            _post(port, token, "/v1/shutdown")
        _stop_proc(proc, timeout=5)
        detail = "\n".join(tail[-8:])
        raise RuntimeError(detail or "无输出") from None
    return proc


def start_agent(
    config: LauncherConfig,
    *,
    log_path: Path,
    port: int | None = None,
    token: str | None = None,
) -> AgentServer:
    """启动 WSL 内 A3；端口固定，失败直接报错而不是换端口。"""
    problems = config.validate()
    if problems:
        raise RuntimeError("；".join(problems))
    require_hardening = _truthy(
        os.environ.get("AGENT_WSL_REQUIRE_HARDENING")
    ) or _truthy(os.environ.get("AGENT_WORKSPACE_REGISTRY"))
    if require_hardening:
        from ubismart.desktop import hardening

        try:
            report = hardening.check(
                config.distro,
                require_no_interop=_truthy(
                    os.environ.get("AGENT_WSL_REQUIRE_NO_INTEROP")
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 探测失败按不通过
            raise RuntimeError(
                f"WSL 加固检查失败：{type(exc).__name__}: {exc}"
            ) from exc
        if not report.ok:
            raise RuntimeError(
                "WSL 加固不满足要求：" + "；".join(report.problems)
            )
        for warning in report.warnings:
            _LOG.warning("WSL 加固提示：%s", warning)
    if config.workspace.startswith("/"):
        ensure_dir(config.distro, config.workspace)
    data_root = f"{home(config.distro)}/.coding-agent"
    for sub in ("audit", "steering"):
        ensure_dir(config.distro, f"{data_root}/{sub}")

    chosen = (
        port
        if port is not None
        else _env_port("AGENT_DESKTOP_AGENT_PORT", DEFAULT_AGENT_PORT)
    )
    if not _port_available(chosen):
        raise RuntimeError(
            f"端口 {chosen} 已被占用；请设置 AGENT_DESKTOP_AGENT_PORT 后重试"
        )

    token = token or secrets.token_urlsafe(32)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    proc = _spawn(
        build_command(config, port=chosen),
        token=token,
        event="coding_agent_agent_server",
        port=chosen,
        log_path=log_path,
    )
    return AgentServer(
        proc=proc, token=token, port=chosen, log_path=log_path
    )


def build_host_broker_command(
    *,
    url: str,
    workspace_root: str,
    workspace_id: str,
    root_handle: str,
    security_tier: str = "lowpriv",
    auto_approve: bool = False,
    journal: str = "",
    allow_write: bool = False,
    allow_exec: bool = False,
    toolchains: str = "",
    snapshot_dir: str = "",
    policy_file: str = "",
    policy_pubkey: str = "",
    policy_pubkey_file: str = "",
    attestation: str = "off",
    attestation_key: str = "",
) -> list[str]:
    """拼出 A2L 子进程的 argv；可选开关按需追加对应参数。"""
    command = [
        sys.executable,
        "-m",
        "ubismart.host_broker",
        "--url",
        url,
        "--workspace-root",
        workspace_root,
        "--workspace-id",
        workspace_id,
        "--root-handle",
        root_handle,
        "--security-tier",
        security_tier,
    ]
    if auto_approve:
        command.append("--auto-approve")
    if journal:
        command.extend(["--journal", journal])
    if allow_write:
        command.append("--allow-write")
    if allow_exec:
        command.append("--allow-exec")
    if snapshot_dir:
        command.extend(["--snapshot-dir", snapshot_dir])
    if policy_file:
        command.extend(["--policy-file", policy_file])
    if policy_pubkey:
        command.extend(["--policy-pubkey", policy_pubkey])
    if policy_pubkey_file:
        command.extend(["--policy-pubkey-file", policy_pubkey_file])
    if attestation and attestation != "off":
        command.extend(["--attestation", attestation])
    if attestation_key:
        command.extend(["--attestation-key", attestation_key])
    for item in _toolchain_args(toolchains):
        command.extend(["--toolchain-json", item])
    return command


def _toolchain_args(raw: str) -> list[str]:
    """配置里可以是 JSON 数组或对象；转成可重复的 --toolchain-json。"""
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    if isinstance(data, dict):
        return [json.dumps(data, ensure_ascii=False)]
    if isinstance(data, list):
        return [
            json.dumps(item, ensure_ascii=False)
            for item in data
            if isinstance(item, dict)
        ]
    return []


def start_host_broker(
    config: LauncherConfig,
    *,
    workspace_root: str,
    workspace_id: str,
    root_handle: str,
    log_path: Path,
    port: int | None = None,
    security_tier: str = "lowpriv",
    auto_approve: bool = False,
    allow_write: bool = False,
    allow_exec: bool = False,
    toolchains: str = "",
    snapshot_dir: str = "",
    policy_file: str = "",
    policy_pubkey: str = "",
    policy_pubkey_file: str = "",
    attestation: str = "off",
    attestation_key: str = "",
) -> HostBrokerProc:
    """在 Windows 本机启动 A2L 子进程；随客户端退出而终止。"""
    chosen = (
        port
        if port is not None
        else _env_port("AGENT_HOST_BROKER_LISTEN_PORT", DEFAULT_HOST_BROKER_PORT)
    )
    url = f"tcp://127.0.0.1:{chosen}"
    command = build_host_broker_command(
        url=url,
        workspace_root=workspace_root,
        workspace_id=workspace_id,
        root_handle=root_handle,
        security_tier=security_tier,
        auto_approve=auto_approve,
        allow_write=allow_write,
        allow_exec=allow_exec,
        toolchains=toolchains,
        snapshot_dir=snapshot_dir,
        policy_file=policy_file,
        policy_pubkey=policy_pubkey,
        policy_pubkey_file=policy_pubkey_file,
        attestation=attestation,
        attestation_key=attestation_key,
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = log_path.open("a", encoding="utf-8")
    creationflags = 0
    if os.name == "nt" and auto_approve:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            command,
            cwd=str(Path.home()),
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
    finally:
        handle.close()
    return HostBrokerProc(proc=proc, port=chosen, log_path=log_path)


def start_control(
    config: LauncherConfig,
    *,
    agent_port: int,
    agent_token: str,
    log_path: Path,
    port: int | None = None,
    token: str | None = None,
    extra_env: dict[str, str] | None = None,
    include_token_in_url: bool = True,
) -> ControlServer:
    """启动 Windows 本机 A2，并把 A3 的地址与 token 注入其环境。"""
    chosen = (
        port
        if port is not None
        else _env_port("AGENT_DESKTOP_CONTROL_PORT", DEFAULT_CONTROL_PORT)
    )
    if not _port_available(chosen):
        raise RuntimeError(
            f"端口 {chosen} 已被占用；请设置 AGENT_DESKTOP_CONTROL_PORT 后重试"
        )

    env = os.environ.copy()
    env.update(
        {
            "AGENT_INTERNAL_URL": f"http://127.0.0.1:{agent_port}",
            "AGENT_INTERNAL_TOKEN": agent_token,
            # A2 的租户默认工作区来自 sandbox.home()；必须与 A3 使用同一发行版，
            # 否则会生成 /home/<windows-user>/agent-ws 而 A3 在 /home/agent。
            "AGENT_WSL_DISTRO": config.distro,
            "PYTHONIOENCODING": "utf-8",
        }
    )
    if str(config.control_db_url or "").strip():
        env["AGENT_CONTROL_DB_URL"] = config.control_db_url.strip()
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    token = token or secrets.token_urlsafe(32)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    proc = _spawn(
        build_control_command(config, port=chosen),
        token=token,
        event="coding_agent_control_plane",
        port=chosen,
        log_path=log_path,
        env=env,
    )
    return ControlServer(
        proc=proc,
        token=token,
        port=chosen,
        log_path=log_path,
        include_token_in_url=include_token_in_url,
    )


def default_workspace(config: LauncherConfig, name: str = "default") -> str:
    """返回该发行版下 `<HOME>/.coding-agent/workspaces/<name>` 路径。"""
    root = home(config.distro)
    return f"{root}/.coding-agent/workspaces/{name}"
