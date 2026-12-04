"""A2L 隔离能力探测：给 doctor 与测试 skip 提供真实可用性。

每项独立 try/except；不可用只记录原因，不抛异常。结果缓存，doctor 用
`force=True` 可重新探测。

为什么需要它：Windows 上没有等价的 bwrap，Job Object、低完整性、
AppContainer、TPM 等能力在不同机器上可用性不同。这里如实探测并暴露
真实可用性，避免文档/UI 宣称并不存在的隔离档（“安全档诚实”不变量）。
探测失败只记为不可用并记录原因，绝不把“没探测到”当成“可用”。
"""

from __future__ import annotations

import os
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_CACHE: IsolationAvailability | None = None


@dataclass(frozen=True, slots=True)
class IsolationAvailability:
    """一次隔离能力探测的结果集合。

    各布尔字段表示对应隔离/证明能力是否真实可用；`reasons` 记录不可用的
    具体原因（用于 doctor 展示），探测成功的项不会出现在里面。
    """

    is_windows: bool = False
    job_object: bool = False
    low_integrity: bool = False
    appcontainer: bool = False
    powershell: bool = False
    tpm: bool = False
    software_attestation: bool = False
    reasons: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """转成可直接塞进 health/doctor 响应的普通字典（含 reasons 副本）。"""
        return {
            "is_windows": self.is_windows,
            "job_object": self.job_object,
            "low_integrity": self.low_integrity,
            "appcontainer": self.appcontainer,
            "powershell": self.powershell,
            "tpm": self.tpm,
            "software_attestation": self.software_attestation,
            "reasons": dict(self.reasons),
        }

    def summary(self) -> str:
        """生成一行人类可读的能力摘要，如 `Job=on · AppContainer=off`。"""
        flags = [
            ("Job", self.job_object),
            ("low-integrity", self.low_integrity),
            ("AppContainer", self.appcontainer),
            ("TPM", self.tpm),
            ("software-attest", self.software_attestation),
        ]
        return " · ".join(
            f"{name}={'on' if available else 'off'}"
            for name, available in flags
        )


def _probe_job(reasons: dict[str, str]) -> bool:
    """探测能否创建 Job Object（进程资源上限）；失败写原因并返回 False。"""
    try:
        from ubismart.host_broker.win_isolation import JobObject

        job = JobObject()
        job.close()
        return True
    except Exception as exc:  # noqa: BLE001 - 探测失败按不可用
        reasons["job_object"] = f"{type(exc).__name__}: {exc}"
        return False


def _probe_low_integrity(reasons: dict[str, str]) -> bool:
    """探测低完整性级别是否可用（把 A2L 降到不可写高权限对象）。"""
    try:
        from ubismart.host_broker.win_isolation import (
            low_integrity_supported,
        )

        return low_integrity_supported()
    except Exception as exc:  # noqa: BLE001
        reasons["low_integrity"] = f"{type(exc).__name__}: {exc}"
        return False


def _probe_appcontainer(reasons: dict[str, str]) -> bool:
    """用临时 profile 构造并关闭 AppContainer，验证能否真正创建隔离档。"""
    try:
        from ubismart.host_broker.win_isolation import (
            AppContainerRunner,
        )

        with tempfile.TemporaryDirectory(prefix="agent-appc-probe-") as tmp:
            runner = AppContainerRunner(
                [],
                profile_name=(
                    "UBISmartProbe_" + uuid.uuid4().hex[:12]
                ),
                out_dir=Path(tmp) / "out",
            )
            runner.close()
        return True
    except Exception as exc:  # noqa: BLE001
        reasons["appcontainer"] = f"{type(exc).__name__}: {exc}"
        return False


def _probe_powershell(reasons: dict[str, str]) -> bool:
    """探测 Windows PowerShell 可执行文件是否存在（TPM 证明依赖它）。"""
    exe = (
        Path(os.environ.get("SystemRoot", r"C:\Windows"))
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    if exe.is_file():
        return True
    reasons["powershell"] = f"找不到 {exe}"
    return False


def _probe_tpm(reasons: dict[str, str]) -> bool:
    """探测 TPM（CNG Platform Crypto Provider）能否创建签名密钥。"""
    try:
        from ubismart.host_broker.attestation import probe_tpm

        available, reason = probe_tpm()
        if not available and reason:
            reasons["tpm"] = reason
        return available
    except Exception as exc:  # noqa: BLE001
        reasons["tpm"] = f"{type(exc).__name__}: {exc}"
        return False


def _probe_software_attestation(reasons: dict[str, str]) -> bool:
    """探测软件 Ed25519 证明是否可用：依赖库存在且密钥目录可写。"""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: F401
            Ed25519PrivateKey,
        )

        from ubismart.host_broker.attestation import default_key_path

        directory = default_key_path().parent
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / f".probe-{uuid.uuid4().hex}.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except Exception as exc:  # noqa: BLE001
        reasons["software_attestation"] = (
            f"{type(exc).__name__}: {exc}"
        )
        return False


def probe_isolation(*, force: bool = False) -> IsolationAvailability:
    """探测并缓存全部隔离能力；非 Windows 直接返回全不可用。

    参数 `force=True` 绕过缓存重新探测（doctor 刷新时用）。结果缓存在模块级
    `_CACHE`，因为探测会启动 PowerShell/创建 profile，开销不应每次调用都付。
    """
    global _CACHE
    if _CACHE is not None and not force:
        return _CACHE
    reasons: dict[str, str] = {}
    windows = os.name == "nt"
    if not windows:
        result = IsolationAvailability(
            is_windows=False,
            reasons={
                "all": "A2L 隔离能力仅支持 Windows；Linux 使用 sandbox/WSL",
            },
        )
        _CACHE = result
        return result
    result = IsolationAvailability(
        is_windows=True,
        job_object=_probe_job(reasons),
        low_integrity=_probe_low_integrity(reasons),
        appcontainer=_probe_appcontainer(reasons),
        powershell=_probe_powershell(reasons),
        tpm=_probe_tpm(reasons),
        software_attestation=_probe_software_attestation(reasons),
        reasons=reasons,
    )
    _CACHE = result
    return result


def appcontainer_required() -> tuple[bool, str]:
    """判断 AppContainer 是否可用；返回 (可用, 不可用原因)。"""
    availability = probe_isolation()
    if availability.appcontainer:
        return True, ""
    return False, availability.reasons.get(
        "appcontainer", "AppContainer 不可用"
    )


__all__ = [
    "IsolationAvailability",
    "appcontainer_required",
    "probe_isolation",
]
