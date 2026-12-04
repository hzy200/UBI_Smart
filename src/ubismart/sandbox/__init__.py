"""执行安全层的公共入口（A4 的一部分）。

本包把模型意图落地为副作用：命令分级（`policy`）、路径双重校验
（`pathguard` + `fs`）、WSL/本地执行（`wsl_exec` / `local_exec`）、
资源上限（`limits`）与写前快照（`snapshots`）都在这里。

不变量：前端（cli/tui/web/desktop）不得导入本包，否则会出现绕过审批的
第二条执行路径；模型只能产出 `{tool, args}`，判定权始终在宿主。
"""

from ubismart.sandbox.backend import build_sandbox
from ubismart.sandbox.fs import FileStat, SandboxFs, SandboxFsError
from ubismart.sandbox.local_exec import LocalLinuxSandbox
from ubismart.sandbox.pathguard import (
    SandboxPathError,
    ensure_inside,
    looks_like_windows_path,
    normalize_root,
    win_to_wsl,
    wsl_to_win,
)
from ubismart.sandbox.policy import CommandLevel, Verdict, classify
from ubismart.sandbox.wsl_exec import (
    ExecResult,
    WslSandbox,
    WslUnavailableError,
    resolve_workspace,
)

__all__ = [
    "CommandLevel",
    "ExecResult",
    "FileStat",
    "LocalLinuxSandbox",
    "SandboxFs",
    "SandboxFsError",
    "SandboxPathError",
    "Verdict",
    "WslSandbox",
    "WslUnavailableError",
    "build_sandbox",
    "classify",
    "ensure_inside",
    "looks_like_windows_path",
    "normalize_root",
    "resolve_workspace",
    "win_to_wsl",
    "wsl_to_win",
]
