"""执行后端选择：Windows 宿主用 WSL，WSL 内 Agent Server 用本地 Linux。

两者暴露同一套 `run` / `home` / `limits` 接口，上层（`SandboxFs`、快照、
工具层）不感知平台差异。后端只决定“命令在哪里跑”，不改变命令分级：
是否放行仍由 `policy` 在宿主持有最终判定权。
"""

from __future__ import annotations

import os
from typing import Any

from ubismart.config import Settings
from ubismart.platform.concurrency import SyncLeasePool
from ubismart.sandbox.local_exec import LocalLinuxSandbox
from ubismart.sandbox.wsl_exec import WslSandbox


def resolve_execution_backend(settings: Settings) -> str:
    """解析配置，返回 `"local"` 或 `"wsl"`。

    显式配置 `local` / `wsl` 时原样采用；其它值（含 `auto`）按宿主平台
    选择：Windows 走 `wsl.exe`，Linux/WSL 内直接执行。非法值不报错而是
    回退到平台默认，保持旧配置的可用性。
    """
    raw = str(getattr(settings, "execution_backend", "") or "auto").lower()
    if raw in {"local", "wsl"}:
        return raw
    # auto：Windows 宿主走 wsl.exe；Linux/WSL 内直接执行。
    return "wsl" if os.name == "nt" else "local"


def build_sandbox(
    settings: Settings, *, slots: SyncLeasePool | None = None
) -> Any:
    """按配置构造执行后端。

    `slots` 是调用方注入的共享并发池（runtime 的 governor），传 None 时
    后端自建一个，避免主 agent、worker 与探测各自打满 WSL。
    """
    if resolve_execution_backend(settings) == "local":
        return LocalLinuxSandbox(settings, slots=slots)
    return WslSandbox(settings, slots=slots)
