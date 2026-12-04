"""Windows 侧调用 WSL 的辅助函数（Phase 1）。"""

from __future__ import annotations

import re
import shlex
import subprocess
import time
from pathlib import Path

from ubismart.platform.paths import strip_wsl_scheme

_WIN_DRIVE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
# 刚 import 完或 WSL 服务刚唤醒时，wsl.exe 可能返回 0xC0000142
# （DLL 初始化失败）。等待片刻重试即可。
_TRANSIENT_CODES = {-1073741502, 3221225794, -1073741515, 3221225781}


def _decode(raw: bytes) -> str:
    """按内容猜测编码：含 NUL 视为 UTF-16LE，否则按 UTF-8 容错解码。

    wsl.exe 的输出编码不稳定（控制台代码页 / `WSL_UTF8=1` 会不同），
    因此不能假设单一编码。
    """
    if b"\x00" in raw:
        return raw.decode("utf-16-le", errors="ignore")
    return raw.decode("utf-8", errors="replace")


def _parse_distros(raw: bytes) -> list[str]:
    """把 `wsl -l -q` 的原始输出逐行清洗成发行版名列表（去 BOM/NUL/空白）。"""
    names = []
    for line in _decode(raw).splitlines():
        name = line.strip().strip("\ufeff\x00").strip()
        if name:
            names.append(name)
    return names


def distro_exists(name: str) -> bool:
    """判断指定发行版是否已安装（依赖 `wsl -l -q`）。"""
    return name in list_distros()


def import_distro(
    name: str, install_dir: str, tar_path: str, *, timeout: int = 900
) -> None:
    """用 `wsl --import` 从 tar 导入专用发行版到 `install_dir`。

    Args:
        name: 新发行版名称。
        install_dir: 落盘的 WSL 发行版目录（父目录会被创建）。
        tar_path: rootfs tar 文件路径。
        timeout: 导入超时（秒）；首次导入较大的 rootfs 需要较长时间。

    Raises:
        RuntimeError: `wsl --import` 返回非零。
    """
    Path(install_dir).parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "wsl.exe",
            "--import",
            name,
            install_dir,
            tar_path,
            "--version",
            "2",
        ],
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"导入 WSL 发行版失败：{_text(proc.stderr) or _text(proc.stdout)}"
        )


def list_distros() -> list[str]:
    """返回已安装的 WSL 发行版名；`wsl.exe` 缺失或超时返回空列表。"""
    try:
        proc = subprocess.run(
            ["wsl.exe", "-l", "-q"],
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    return _parse_distros(proc.stdout)


def run(
    distro: str, script: str, *, timeout: int = 30, attempts: int = 4
) -> subprocess.CompletedProcess:
    """在指定发行版内用 `bash -lc` 执行脚本。

    Args:
        distro: 目标发行版名。
        script: 交给 bash 的脚本文本。
        timeout: 单次调用超时（秒）。
        attempts: 最大尝试次数，仅对 WSL 瞬时错误重试。

    Returns:
        最后一次 `subprocess.CompletedProcess`。

    Why:
        刚唤醒 WSL 或刚 import 完时，`wsl.exe` 可能返回 `0xC0000142` 等 DLL
        初始化错误（见 `_TRANSIENT_CODES`）。这类瞬时码重试即可；其余退出码
        立即返回，交由调用方判断，不能把命令失败也当成传输故障重试。
    """
    last: subprocess.CompletedProcess | None = None
    for attempt in range(max(1, attempts)):
        last = subprocess.run(
            [
                "wsl.exe",
                "-d",
                distro,
                "--",
                "/bin/bash",
                "-lc",
                script,
            ],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if last.returncode not in _TRANSIENT_CODES:
            return last
        if attempt + 1 < attempts:
            time.sleep(1.0)
    assert last is not None
    return last


def _text(raw: bytes) -> str:
    """解码子进程输出并去掉首尾空白。"""
    return _decode(raw).strip()


def home(distro: str) -> str:
    """返回该发行版默认用户的 `$HOME`。

    Raises:
        RuntimeError: 取不到以 `/` 开头的绝对路径（发行版不可用等）。
    """
    proc = run(distro, 'printf "%s" "$HOME"')
    value = _text(proc.stdout)
    if proc.returncode != 0 or not value.startswith("/"):
        raise RuntimeError(
            f"无法获取 {distro} 的 HOME："
            f"{_text(proc.stderr) or proc.returncode}"
        )
    return value


def python_status(distro: str, python: str) -> tuple[bool, str]:
    """检查给定解释器能否导入本项目依赖。

    Returns:
        `(ok, detail)`：能导入 fastapi/uvicorn/langgraph/pydantic/ubismart
        且打印 `ok` 时为 True；`detail` 是输出或错误信息。
    """
    script = (
        f"{shlex.quote(python)} -c "
        "\"import fastapi, uvicorn, langgraph, pydantic, ubismart; "
        "print('ok')\" 2>&1"
    )
    try:
        proc = run(distro, script, timeout=30)
    except subprocess.TimeoutExpired:
        return False, "检查超时"
    text = _text(proc.stdout) or _text(proc.stderr)
    return proc.returncode == 0 and "ok" in text, text


def ensure_dir(distro: str, path: str) -> None:
    """在发行版内 `mkdir -p` 指定目录。

    Raises:
        RuntimeError: 创建失败（权限/路径非法等）。
    """
    proc = run(distro, f"mkdir -p {shlex.quote(path)}")
    if proc.returncode != 0:
        raise RuntimeError(
            f"无法创建 WSL 目录 {path}：{_text(proc.stderr) or proc.returncode}"
        )


def to_wsl_path(path: str) -> str:
    """Windows 路径 → WSL 路径；已是 POSIX 路径则原样返回。

    支持 `C:\\dir\\x`（→ `/mnt/c/dir/x`）、`\\\\wsl$\\Distro\\home\\u` 与
    `//wsl$/Distro/home/u`（→ `/home/u`），并去掉 Git Bash/MSYS 注入的
    `wsl:` 前缀。无法识别的输入只做反斜杠归一，不猜挂载点。
    """
    # Git Bash / MSYS 会把以 `/` 开头的参数改写成 Windows 路径；`wsl:` 前缀
    # 是文档约定的绕行方式，这里必须先去掉前缀再判断。
    text = strip_wsl_scheme(str(path or "").strip().strip('"'))
    if not text:
        return ""
    if text.startswith("\\\\wsl$\\") or text.startswith("//wsl$/"):
        parts = [p for p in text.replace("\\", "/").split("/") if p]
        # \\wsl$\Ubuntu\home\user -> ['wsl$', 'Ubuntu', 'home', 'user']
        if len(parts) >= 3:
            return "/" + "/".join(parts[2:])
    match = _WIN_DRIVE.match(text)
    if match:
        drive, rest = match.groups()
        return f"/mnt/{drive.lower()}/{rest.replace(chr(92), '/')}"
    return text.replace("\\", "/")
