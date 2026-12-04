"""Phase G：端到端脚本入口（不启动 WSL）。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "phase_g_e2e.py"


def test_help() -> None:
    """冒烟校验 Phase G 脚本入口：子进程跑 --help 应成功并列出关键参数。

    只验证 CLI 契约（退出码与选项字符串），不真正启动 WSL，
    因此可以在没有沙箱的 CI 上稳定运行。
    """
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0
    assert "--source" in result.stdout
    assert "--distro" in result.stdout
