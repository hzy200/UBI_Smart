"""受控执行：只允许已注册工具链的 argv，且只在 AppContainer 内运行。

这里校验的是“能不能执行”，真正的隔离由 `AppContainerRunner` 提供。
不接受 shell 字符串，也不把宿主 `PATH` 透给子进程。
"""

from __future__ import annotations

import os
from typing import Any

from ubismart.host_broker.errors import BrokerOpError
from ubismart.host_broker.paths import HostPathError, HostPathPolicy
from ubismart.host_broker.protocol import (
    EXEC_UNAVAILABLE,
    INVALID_REQUEST,
    TIMEOUT,
    TOOLCHAIN_UNAVAILABLE,
)
from ubismart.host_broker.toolchain import ToolchainRef, ToolchainRegistry
from ubismart.host_broker.win_isolation import IsolationError

MAX_ARGV = 128
MAX_ARG_LENGTH = 4096
MAX_TIMEOUT_S = 600.0
DEFAULT_TIMEOUT_S = 60.0
DEFAULT_CAPTURE = 200_000


def _argv(payload: dict[str, Any]) -> list[str]:
    """提取并校验 argv：非空、数量/长度受限、不含 NUL。

    只接受 argv 数组、不接受 shell 字符串，从源头杜绝命令拼接/注入；NUL
    会被底层按截断处理，因此这里直接拒绝。
    """
    raw = payload.get("argv")
    if not isinstance(raw, list) or not raw:
        raise BrokerOpError(INVALID_REQUEST, "argv 必须是非空数组")
    if len(raw) > MAX_ARGV:
        raise BrokerOpError(INVALID_REQUEST, "argv 参数过多")
    argv: list[str] = []
    for item in raw:
        text = str(item)
        if not text or len(text) > MAX_ARG_LENGTH or "\x00" in text:
            raise BrokerOpError(INVALID_REQUEST, "argv 参数非法")
        argv.append(text)
    return argv


def _env(toolchain: ToolchainRef, writable_dir: str) -> dict[str, str]:
    """构造最小执行环境：不透传宿主环境，PATH 只指向工具链根。

    显式白名单而非继承 `os.environ`，避免把宿主的 `*_API_KEY`、代理等敏感
    变量带进子进程；TEMP/TMP 指向受控可写目录。
    """
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    env = {
        "SystemRoot": system_root,
        "WINDIR": system_root,
        "TEMP": writable_dir,
        "TMP": writable_dir,
        "PATH": toolchain.root,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
        "NO_COLOR": "1",
    }
    return {key: value for key, value in env.items() if value}


def run_host_exec(
    *,
    runner: Any,
    toolchain: ToolchainRef,
    registry: ToolchainRegistry,
    toolchain_id: str,
    payload: dict[str, Any],
    workspace_root: str,
    output_roots: list[str],
    path_policy: HostPathPolicy,
) -> dict[str, Any]:
    """在 AppContainer 内执行一条已注册工具链命令。

    安全边界：命令名必须在工具链白名单内、可执行文件必须能解析到注册根；
    cwd 经路径守卫限定在工作区内；执行前确保 `output_roots` 存在且非空，
    子进程只对这些目录可写。真正的隔离由 `runner`（AppContainer）提供，
    本函数只做“能不能执行”的判定与最小环境构造。
    """
    argv = _argv(payload)
    command = argv[0]
    if command not in toolchain.commands:
        raise BrokerOpError(
            TOOLCHAIN_UNAVAILABLE,
            f"工具链 {toolchain_id} 不允许命令 {command!r}",
        )
    executable = registry.resolve(toolchain_id, command)
    if not executable:
        raise BrokerOpError(
            TOOLCHAIN_UNAVAILABLE, f"工具链 {toolchain_id} 未注册命令 {command!r}"
        )

    relative_cwd = str(payload.get("cwd") or ".")
    try:
        cwd = path_policy.resolve_child(workspace_root, relative_cwd)
    except HostPathError as exc:
        raise BrokerOpError(exc.code, exc.message) from exc
    if not os.path.isdir(cwd):
        raise BrokerOpError(INVALID_REQUEST, f"工作目录不存在：{relative_cwd}")
    if not output_roots:
        raise BrokerOpError(
            EXEC_UNAVAILABLE, "工具链未声明 output_roots，拒绝执行"
        )
    for path in output_roots:
        os.makedirs(path, exist_ok=True)

    try:
        timeout = float(payload.get("timeout_s", DEFAULT_TIMEOUT_S))
        capture_limit = int(
            payload.get("capture_limit", DEFAULT_CAPTURE)
        )
    except (TypeError, ValueError) as exc:
        raise BrokerOpError(
            INVALID_REQUEST, "timeout_s/capture_limit 必须是数字"
        ) from exc
    timeout = max(1.0, min(timeout, MAX_TIMEOUT_S))
    capture_limit = max(1024, min(capture_limit, 2_000_000))
    env = _env(toolchain, output_roots[0])

    try:
        result = runner.exec(
            [executable, *argv[1:]],
            cwd=cwd,
            timeout=timeout,
            env=env,
            capture_limit=capture_limit,
        )
    except IsolationError as exc:
        raise BrokerOpError(EXEC_UNAVAILABLE, str(exc)) from exc

    result = dict(result)
    result["toolchain"] = toolchain_id
    result["command"] = command
    if result.get("timed_out"):
        result["error_code"] = TIMEOUT
    return result
