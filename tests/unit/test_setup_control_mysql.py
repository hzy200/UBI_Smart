"""控制面 MySQL 初始化脚本：建库/建用户/授权语句、口令与 URL 脱敏。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from setup_control_mysql import (  # noqa: E402
    _password,
    build_statements,
    main,
    target_url,
)


def test_help() -> None:
    """`--help` 正常退出，并列出管理连接与查看 URL 两个关键选项。"""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "setup_control_mysql.py"), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0
    assert "--admin-url" in result.stdout
    assert "--show-url" in result.stdout


def test_build_statements() -> None:
    """生成的语句包含建库（utf8mb4）、建用户与授权三部分。"""
    statements = build_statements(
        "coding_agent", "coding_agent", "a" * 24
    )
    assert statements[0].startswith("CREATE DATABASE")
    assert "utf8mb4" in statements[0]
    assert any("CREATE USER" in item for item in statements)
    assert any("GRANT SELECT" in item for item in statements)


def test_invalid_identifier_is_rejected() -> None:
    """库名/用户名含非法字符（如连字符）时拒绝，避免拼接进 SQL。"""
    with pytest.raises(ValueError):
        build_statements("bad-name", "user", "a" * 24)


def test_password_validation() -> None:
    """口令过短或含引号时拒绝，合法口令原样返回。"""
    with pytest.raises(ValueError):
        _password("short")
    with pytest.raises(ValueError):
        _password("has'quote" + "a" * 20)
    assert _password("a" * 24) == "a" * 24


def test_target_url_redaction() -> None:
    """展示用的 URL 默认隐藏口令，只留掩码。"""
    url = target_url(
        "127.0.0.1", 3306, "coding_agent", "agent", "a" * 24
    )
    redacted = url.render_as_string(hide_password=True)
    assert "***" in redacted
    assert "a" * 24 not in redacted


def test_show_url_reveals_password() -> None:
    """显式要求 `--show-url` 时才显示明文口令，且不再出现掩码。"""
    url = target_url(
        "127.0.0.1", 3306, "coding_agent", "agent", "a" * 24
    )
    shown = url.render_as_string(hide_password=False)
    assert "a" * 24 in shown
    assert "***" not in shown


def test_dry_run(capsys) -> None:
    """dry-run 只输出 JSON 计划、不连库，URL 中的口令仍需被脱敏。"""
    assert main(["--dry-run"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["url"].endswith("coding_agent")
    assert "<redacted>" in json.dumps(payload)
