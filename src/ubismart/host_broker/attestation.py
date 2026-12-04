# ruff: noqa: E501 - 内嵌 PowerShell 脚本按可读性保留长行
"""设备证明：对连接 nonce 签名，证明持有登记的私钥。

优先尝试 Windows TPM（CNG Platform Crypto Provider，ECDSA P-256）；
不可用时回退到持久软件 Ed25519 密钥，并在 evidence 中如实标注类型。
这不是 PCR quote / 远程启动证明，只证明密钥驻留与持有。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import subprocess
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)

ATTESTATION_OFF = "off"
ATTESTATION_AUTO = "auto"
ATTESTATION_REQUIRE = "require"

KIND_SOFTWARE = "software-ed25519"
KIND_TPM = "tpm2-ecdsa-p256"


class AttestationError(RuntimeError):
    """设备证明校验失败（签名无效、公钥非法、类型未知）。

    这是“可以拒绝连接”的失败：acceptor/client 收到后应 fail closed，
    而不是降级为无证明。
    """


class AttestationUnavailable(AttestationError):
    """设备证明不可用（缺 TPM、缺 PowerShell、密钥文件损坏等）。"""


def default_key_path() -> Path:
    """返回软件 Ed25519 设备密钥的默认路径（用户本地目录）。"""
    base = (
        os.environ.get("LOCALAPPDATA")
        or os.environ.get("TMPDIR")
        or "/tmp"
    )
    return Path(base) / "CodingAgent" / "device-attestation.key"


@dataclass(frozen=True, slots=True)
class AttestationEvidence:
    """一次设备证明的产物：证明类型、公钥（base64）与对 nonce 的签名。

    `kind` 明确标注是 TPM（`tpm2-ecdsa-p256`）还是软件回退
    （`software-ed25519`），不把软件证明伪装成硬件证明。
    """

    kind: str
    public_key: str
    signature: str

    def to_meta(self) -> dict[str, str]:
        """展开成 hello meta 的键值，供服务端读取并验签。"""
        return {
            "attestation_kind": self.kind,
            "device_public_key": self.public_key,
            "attestation_signature": self.signature,
        }


class DeviceIdentity:
    """设备证明身份的抽象：暴露公钥并对挑战消息签名。"""

    kind = ""

    def public_key(self) -> str:
        """返回 base64 编码的公钥（便于台账预登记）。"""
        raise NotImplementedError

    def attest(self, message: str) -> AttestationEvidence:
        """对消息签名并返回证明证据；子类决定用 TPM 还是软件密钥。"""
        raise NotImplementedError


class SoftwareKeyIdentity(DeviceIdentity):
    """持久软件 Ed25519 设备密钥：TPM 不可用时的回退证明。

    只能证明“持有该私钥”，不提供硬件背书或启动度量；`kind` 如实标注为
    软件，避免服务端把它当成 TPM 级证明。
    """

    kind = KIND_SOFTWARE

    def __init__(self, key_path: str | Path | None = None) -> None:
        """加载或生成软件密钥并准备锁。"""
        self.key_path = Path(key_path or default_key_path())
        self._lock = threading.Lock()
        self._private = self._load_or_create()

    def _load_or_create(self):
        """读取已有密钥，不存在则生成并原子落盘；损坏时抛不可用。

        写入走“临时文件 + `os.replace`”保证原子性，避免崩溃留下半截密钥。
        非 Windows 上尽力 `chmod 0600` 收紧权限（Windows 依赖目录 ACL）。
        """
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = self.key_path.read_bytes()
        except FileNotFoundError:
            data = b""
        except OSError as exc:
            raise AttestationUnavailable(
                f"无法读取设备证明密钥：{exc}"
            ) from exc
        if data:
            try:
                return serialization.load_pem_private_key(
                    data, password=None
                )
            except (ValueError, TypeError) as exc:
                raise AttestationUnavailable(
                    f"设备证明密钥无效：{exc}"
                ) from exc
        private = Ed25519PrivateKey.generate()
        pem = private.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        temp = self.key_path.with_name(
            f".{self.key_path.name}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temp.write_bytes(pem)
            if os.name != "nt":
                try:
                    temp.chmod(0o600)
                except OSError:
                    pass
            os.replace(temp, self.key_path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
        return private

    def public_key(self) -> str:
        """返回原始 32 字节 Ed25519 公钥的 base64。"""
        from cryptography.hazmat.primitives import serialization

        raw = self._private.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return base64.b64encode(raw).decode("ascii")

    def attest(self, message: str) -> AttestationEvidence:
        """对 UTF-8 消息签名；加锁避免并发签名共享私钥对象。"""
        with self._lock:
            signature = self._private.sign(message.encode("utf-8"))
        return AttestationEvidence(
            kind=self.kind,
            public_key=self.public_key(),
            signature=base64.b64encode(signature).decode("ascii"),
        )


def _powershell_exe() -> str:
    """定位系统自带的 Windows PowerShell 可执行文件路径。"""
    return str(
        Path(os.environ.get("SystemRoot", r"C:\Windows"))
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )


def _run_powershell(script: str, *, timeout: float = 30.0) -> dict[str, Any]:
    """以 `-EncodedCommand` 运行 PowerShell 脚本并解析其 JSON 输出。

    使用编码命令而非拼接参数，避免引号/转义注入；`-NoProfile -NonInteractive`
    保证可复现且不卡在交互提示。失败统一抛 `AttestationUnavailable`（fail
    closed），不吞掉错误。
    """
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        result = subprocess.run(
            [
                _powershell_exe(),
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AttestationUnavailable(f"PowerShell 不可用：{exc}") from exc
    if result.returncode != 0:
        raise AttestationUnavailable(
            f"TPM 证明失败：{result.stderr.strip() or result.stdout.strip()}"
        )
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise AttestationUnavailable(
            f"TPM 证明输出不可解析：{result.stdout[:200]}"
        ) from exc


class TpmKeyIdentity(DeviceIdentity):
    """基于 Windows TPM（CNG Platform Crypto Provider）的 ECDSA P-256 身份。

    密钥不可导出（ExportPolicy=None），签名在 TPM 内完成；这比软件密钥更难
    复制，但仍只证明“密钥驻留且可签名”，不是 PCR quote / 远程启动度量。
    """

    kind = KIND_TPM

    def __init__(self, a2l_id: str) -> None:
        """校验平台、按 a2l_id 派生密钥名并确保 TPM 密钥存在。"""
        if os.name != "nt":
            raise AttestationUnavailable("TPM 仅支持 Windows")
        digest = hashlib.sha256(
            str(a2l_id or "").encode("utf-8")
        ).hexdigest()[:16]
        self.key_name = f"CodingAgent-A2L-{digest}"
        self._lock = threading.Lock()
        self._public = self._ensure_key()

    def _ensure_key(self) -> str:
        """打开或创建 TPM 命名密钥，返回未压缩点编码的 P-256 公钥。

        密钥名由 `a2l_id` 派生，保证同一设备身份复用同一密钥；导出策略设为
        None，私钥永不出 TPM。
        """
        name = json.dumps(self.key_name)
        script = f"""$ErrorActionPreference='Stop'
$name={name}
$provider=New-Object System.Security.Cryptography.CngProvider('Microsoft Platform Crypto Provider')
try {{
  $key=[System.Security.Cryptography.CngKey]::Open($name, $provider, [System.Security.Cryptography.CngKeyOpenOptions]::None)
}} catch {{
  $params=New-Object System.Security.Cryptography.CngKeyCreationParameters
  $params.Provider=$provider
  $params.KeyUsage=[System.Security.Cryptography.CngKeyUsages]::Signing
  $params.ExportPolicy=[System.Security.Cryptography.CngExportPolicies]::None
  $key=[System.Security.Cryptography.CngKey]::Create([System.Security.Cryptography.CngAlgorithm]::ECDsaP256, $name, $params)
}}
$ecdsa=New-Object System.Security.Cryptography.ECDsaCng($key)
$pub=$ecdsa.ExportParameters($false)
@{{
  x=[Convert]::ToBase64String($pub.Q.X);
  y=[Convert]::ToBase64String($pub.Q.Y)
}} | ConvertTo-Json -Compress
"""
        data = _run_powershell(script)
        try:
            x = base64.b64decode(str(data["x"]), validate=True)
            y = base64.b64decode(str(data["y"]), validate=True)
        except (KeyError, ValueError, TypeError) as exc:
            raise AttestationUnavailable(
                "TPM 公钥输出格式错误"
            ) from exc
        if len(x) != 32 or len(y) != 32:
            raise AttestationUnavailable("TPM 公钥长度错误")
        return base64.b64encode(b"\x04" + x + y).decode("ascii")

    def public_key(self) -> str:
        """返回缓存的公钥（创建时已读取，无需再次访问 TPM）。"""
        return self._public

    def attest(self, message: str) -> AttestationEvidence:
        """在 TPM 内对消息签名；加锁串行化对同一密钥的签名调用。"""
        name = json.dumps(self.key_name)
        payload = base64.b64encode(
            message.encode("utf-8")
        ).decode("ascii")
        script = f"""$ErrorActionPreference='Stop'
$name={name}
$data=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}'))
$provider=New-Object System.Security.Cryptography.CngProvider('Microsoft Platform Crypto Provider')
$key=[System.Security.Cryptography.CngKey]::Open($name, $provider, [System.Security.Cryptography.CngKeyOpenOptions]::None)
$ecdsa=New-Object System.Security.Cryptography.ECDsaCng($key)
$sig=$ecdsa.SignData([Text.Encoding]::UTF8.GetBytes($data))
@{{
  signature=[Convert]::ToBase64String($sig)
}} | ConvertTo-Json -Compress
"""
        with self._lock:
            data = _run_powershell(script)
        try:
            signature = str(data["signature"])
        except (KeyError, TypeError) as exc:
            raise AttestationUnavailable(
                "TPM 签名输出格式错误"
            ) from exc
        return AttestationEvidence(
            kind=self.kind,
            public_key=self.public_key(),
            signature=signature,
        )


def probe_tpm() -> tuple[bool, str]:
    """尝试创建并删除一个临时 CNG/TPM 密钥；不留下持久状态。"""
    if os.name != "nt":
        return False, "仅 Windows"
    name = f"UBISmartProbe-{uuid.uuid4().hex[:8]}"
    script = f"""$ErrorActionPreference='Stop'
$name={json.dumps(name)}
$ok=$false
$err=''
$key=$null
try {{
  $provider=New-Object System.Security.Cryptography.CngProvider('Microsoft Platform Crypto Provider')
  $params=New-Object System.Security.Cryptography.CngKeyCreationParameters
  $params.Provider=$provider
  $params.KeyUsage=[System.Security.Cryptography.CngKeyUsages]::Signing
  $params.ExportPolicy=[System.Security.Cryptography.CngExportPolicies]::None
  $key=[System.Security.Cryptography.CngKey]::Create([System.Security.Cryptography.CngAlgorithm]::ECDsaP256, $name, $params)
  $ok=$true
}} catch {{
  $err=$_.Exception.Message
}}
if ($key -ne $null) {{ try {{ $key.Delete() }} catch {{}} }}
@{{
  ok=$ok;
  error=$err
}} | ConvertTo-Json -Compress
"""
    try:
        data = _run_powershell(script)
    except AttestationUnavailable as exc:
        return False, str(exc)
    return bool(data.get("ok")), str(data.get("error") or "")


def build_device_identity(
    mode: str,
    *,
    a2l_id: str,
    key_path: str | Path | None = None,
) -> DeviceIdentity | None:
    """按模式构造设备身份；`off` 返回 None，表示不提供证明。

    `auto` 优先 TPM、失败回退软件密钥；`tpm` 要求 TPM 不可回退；
    `require` 语义等同 auto（存在设备身份即需通过验收）。未知模式抛出，
    避免静默降级为“无证明”。
    """
    mode = str(mode or ATTESTATION_OFF).strip().lower()
    if mode == ATTESTATION_OFF or not mode:
        return None
    if mode not in {ATTESTATION_AUTO, ATTESTATION_REQUIRE, "tpm"}:
        raise AttestationUnavailable(f"未知 attestation 模式：{mode}")
    try:
        return TpmKeyIdentity(a2l_id)
    except AttestationUnavailable as exc:
        if mode == "tpm":
            raise
        _LOG.warning("TPM 不可用，回退软件设备密钥：%s", exc)
    return SoftwareKeyIdentity(key_path)


def verify_evidence(
    *,
    kind: str,
    public_key_b64: str,
    message: str,
    signature_b64: str,
) -> None:
    """校验设备证明证据；成功静默返回，失败抛 `AttestationError`。

    按 `kind` 选择 Ed25519 或 ECDSA P-256 校验；ECDSA 签名可能是原始
    r||s（64 字节）或标准 DER，二者都接受。无法识别的类型一律拒绝
    （fail closed），不猜测算法。
    """
    try:
        public = base64.b64decode(public_key_b64, validate=True)
        signature = base64.b64decode(signature_b64, validate=True)
    except (ValueError, TypeError) as exc:
        raise AttestationError("公钥或签名不是 base64") from exc
    kind = str(kind or "").lower()
    data = message.encode("utf-8")
    try:
        if "ed25519" in kind:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PublicKey,
            )

            try:
                Ed25519PublicKey.from_public_bytes(public).verify(
                    signature, data
                )
            except InvalidSignature as exc:
                raise AttestationError("设备签名无效") from exc
            return
        if "ecdsa" in kind or "tpm" in kind:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.asymmetric.utils import (
                encode_dss_signature,
            )

            key = ec.EllipticCurvePublicKey.from_encoded_point(
                ec.SECP256R1(), public
            )
            if len(signature) == 64:
                r = int.from_bytes(signature[:32], "big")
                s = int.from_bytes(signature[32:], "big")
                signature = encode_dss_signature(r, s)
            try:
                key.verify(signature, data, ec.ECDSA(hashes.SHA256()))
            except InvalidSignature as exc:
                raise AttestationError("设备签名无效") from exc
            return
    except (ValueError, TypeError) as exc:
        raise AttestationError(f"设备公钥无效：{exc}") from exc
    raise AttestationError(f"未知证明类型：{kind!r}")


__all__ = [
    "ATTESTATION_AUTO",
    "ATTESTATION_OFF",
    "ATTESTATION_REQUIRE",
    "KIND_SOFTWARE",
    "KIND_TPM",
    "AttestationError",
    "AttestationEvidence",
    "AttestationUnavailable",
    "DeviceIdentity",
    "SoftwareKeyIdentity",
    "TpmKeyIdentity",
    "build_device_identity",
    "default_key_path",
    "verify_evidence",
]
