"""GUI 注入的 provider 密钥存储。

密钥只进 OS 密钥环（Windows Credential Manager / Linux Secret Service），
不写入 `.env`、不返回给前端、不写日志。未安装 `keyring` 时显式失败，
而不是退化成明文文件。
"""

from __future__ import annotations

from typing import Any

_SERVICE = "coding-agent"


class SecretStoreUnavailable(RuntimeError):
    """可选依赖 `keyring` 缺失时抛出，调用方应显式失败而非退化成明文。"""


class SecretStore:
    """基于 OS 密钥环的 provider 密钥存取（`service` 即命名空间）。"""

    def __init__(self, service: str = _SERVICE) -> None:
        """保存密钥环服务名（即命名空间）。"""
        self.service = service

    def _backend(self) -> Any:
        """懒加载 `keyring`；未安装时抛 `SecretStoreUnavailable`。"""
        try:
            import keyring
        except ImportError as exc:  # pragma: no cover - 取决于可选依赖
            raise SecretStoreUnavailable(
                '未安装 keyring。请运行：pip install -e ".[secrets]"'
            ) from exc
        return keyring

    def get(self, name: str) -> str:
        """读取密钥；依赖缺失或密钥环不可用时返回空串（按未配置处理）。"""
        try:
            return str(self._backend().get_password(self.service, name) or "")
        except SecretStoreUnavailable:
            return ""
        except Exception:  # noqa: BLE001 - 密钥环不可用时按未配置处理
            return ""

    def set(self, name: str, value: str) -> None:
        """写入密钥；依赖缺失时抛错，调用方需显式处理。"""
        backend = self._backend()
        backend.set_password(self.service, name, value)

    def delete(self, name: str) -> None:
        """删除密钥；不存在或后端报错时视为已删除（幂等）。"""
        try:
            self._backend().delete_password(self.service, name)
        except Exception:  # noqa: BLE001 - 不存在时视为已删除
            pass

    def has(self, name: str) -> bool:
        """密钥存在且非空时返回 True。"""
        return bool(self.get(name))
