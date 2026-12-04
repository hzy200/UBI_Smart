"""RFC-0001：扫描 provider 与失败策略。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ubismart.config import Settings
from ubismart.workspace import scan as scan_module
from ubismart.workspace.scan import (
    ClamavScanner,
    NoopScanner,
    ScanUnavailable,
    build_scanner,
)


def _settings(**kwargs) -> Settings:
    """构造带覆盖项的测试配置。"""
    data = {"_env_file": None}
    data.update(kwargs)
    return Settings(**data)


def test_noop_returns_skipped() -> None:
    """空扫描器返回 skipped，不做任何扫描。"""
    assert NoopScanner().scan("/tmp").status == "skipped"


def test_build_scanner_selects_provider() -> None:
    """按配置选择 none 或 clamav 对应的扫描器。"""
    assert isinstance(
        build_scanner(_settings(workspace_scan_provider="none")),
        NoopScanner,
    )
    assert isinstance(
        build_scanner(_settings(workspace_scan_provider="clamav")),
        ClamavScanner,
    )


def test_clamav_missing_binary_is_unavailable(monkeypatch) -> None:
    """找不到 clamscan 时报告扫描不可用。"""
    monkeypatch.setattr(scan_module.shutil, "which", lambda _name: None)
    with pytest.raises(ScanUnavailable):
        ClamavScanner().scan("/tmp")


def test_clamav_status_mapping(monkeypatch) -> None:
    """clamscan 返回码 0、1、2 分别映射 clean、warn 与不可用。"""
    monkeypatch.setattr(
        scan_module.shutil, "which", lambda _name: "/usr/bin/clamscan"
    )

    def fake_run(*_args, **_kwargs):
        """返回 exit 0 的空 clamscan 结果。"""
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(scan_module.subprocess, "run", fake_run)
    assert ClamavScanner().scan("/tmp").status == "clean"

    monkeypatch.setattr(
        scan_module.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=1, stdout="FOUND", stderr=""
        ),
    )
    result = ClamavScanner().scan("/tmp")
    assert result.status == "warn"
    assert "FOUND" in result.detail

    monkeypatch.setattr(
        scan_module.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=2, stdout="error", stderr=""
        ),
    )
    with pytest.raises(ScanUnavailable):
        ClamavScanner().scan("/tmp")


def test_clamav_timeout_is_unavailable(monkeypatch) -> None:
    """clamscan 超时按不可用处理。"""
    import subprocess

    monkeypatch.setattr(
        scan_module.shutil, "which", lambda _name: "/usr/bin/clamscan"
    )

    def timeout(*_args, **_kwargs):
        """抛 TimeoutExpired 模拟扫描超时。"""
        raise subprocess.TimeoutExpired("clamscan", 1)

    monkeypatch.setattr(scan_module.subprocess, "run", timeout)
    with pytest.raises(ScanUnavailable):
        ClamavScanner().scan("/tmp")
