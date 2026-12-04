"""Phase G：部署冒烟脚本入口。

只验证脚本能正常解析 `--help` 并列出 `--distro`/`--workspace`，
完整部署演练需在真实环境中手动执行。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "phase_g_smoke.py"


def test_help() -> None:
    """脚本 --help 正常退出，并列出发行版与工作区两个参数。"""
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
    assert "--distro" in result.stdout
    assert "--workspace" in result.stdout
