"""路径守卫与 Windows ↔ WSL 路径转换（兼容层）。

实现已移到中立的 `ubismart.platform.paths`，这样控制面（A2）也能复用词法校验，
而不必依赖执行面。本模块保留原有导入路径与 `SandboxPathError` 名字。

路径安全是**双重校验**，两层都必须存在：

1. 此处 `ensure_inside` 做**词法**归一化：解析 `..`、`~` 与绝对路径后，
   结果必须落在工作区根内。它零 I/O，能挡住“模型直接给越界路径”。
2. `sandbox/fs.py` 在沙箱内对目标做 `realpath`：解析符号链接（含悬空链接）
   后再判一次是否仍在工作区内。词法层看不到链接指向，只有它能堵住
   “先在工作区建一个指向 /etc 的链接，再让文件工具读写”的逃逸。

任一层都不能删；词法是快速失败，realpath 才是文件工具路径的硬约束。
"""

from __future__ import annotations

from ubismart.platform.paths import (
    PathGuardError,
    SandboxPathError,
    ensure_inside,
    is_within,
    looks_like_windows_path,
    normalize_root,
    normalize_wsl,
    strip_wsl_scheme,
    win_to_wsl,
    wsl_to_win,
)

__all__ = [
    "PathGuardError",
    "SandboxPathError",
    "ensure_inside",
    "is_within",
    "looks_like_windows_path",
    "normalize_root",
    "normalize_wsl",
    "strip_wsl_scheme",
    "win_to_wsl",
    "wsl_to_win",
]
