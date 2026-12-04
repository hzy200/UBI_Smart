"""Phase F：迁移/回滚演练与压测脚本的命令行入口、SQLite 全流程。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DRILL = ROOT / "scripts" / "phase_f_drill.py"
BENCH = ROOT / "scripts" / "phase_f_bench.py"


def _run(script: Path, *args: str) -> subprocess.CompletedProcess:
    """以当前解释器运行脚本并捕获输出，返回完成结果。"""
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )


def test_drill_help() -> None:
    """演练脚本 --help 正常退出，并暴露 MySQL 连接参数。"""
    result = _run(DRILL, "--help")
    assert result.returncode == 0, result.stderr
    assert "--mysql-url" in result.stdout


def test_sqlite_drill_upgrade_downgrade_backup_restore() -> None:
    """SQLite 上跑通 升级→降级清空→再升级+备份→恢复 全链路，并给出 JSON 报告。"""
    result = _run(DRILL)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is True
    sqlite = report["sqlite"]
    assert sqlite["downgraded"] is True
    assert sqlite["empty_after_reupgrade"] is True
    assert sqlite["restored_title"] == "before"
    # 不写死 revision：演练脚本本身已校验恢复后与迁移脚本 head 一致。
    assert sqlite["revision"] == sqlite["upgrade"]["revision"]


def test_bench_help() -> None:
    """压测脚本 --help 正常退出，并同样提供 MySQL 连接参数。"""
    result = _run(BENCH, "--help")
    assert result.returncode == 0, result.stderr
    assert "--mysql-url" in result.stdout
