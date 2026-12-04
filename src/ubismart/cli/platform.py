"""CLI 的平台探测适配器。

这是前端层唯一允许触达 `WslSandbox` 的窄接口，只服务 `doctor` 与
`sandbox-init`。它**不提供"执行命令"的能力**：四个方法都是固定意图
（`identity` / `which` / `dir_exists` / `ensure_dir`），实现放在 A4 的
`sandbox/probe.py`，CLI 只负责转发 —— 前端层没有第二个 shell（TD-032）。
"""

from __future__ import annotations

from ubismart.config import Settings
from ubismart.sandbox import probe as _probe
from ubismart.sandbox.probe import SandboxProbeError, ShellIdentity
from ubismart.sandbox.wsl_exec import WslSandbox
from ubismart.sandbox.wsl_exec import resolve_workspace as _resolve_workspace

# `SandboxProbeError` 在这里被转出：CLI 命令层不该直接 import `sandbox`，
# 否则就绕过了"前端层只经窄接口触达沙箱"的约束。
__all__ = ["SandboxProbe", "SandboxProbeError", "resolve_workspace"]


class SandboxProbe:
    """CLI 侧只读/建目录用的沙箱探测代理。

    只暴露固定意图方法，不提供执行任意命令的入口；真正的探测实现位于
    `sandbox/probe.py`，这里仅转发 —— 前端层没有第二条 shell（TD-032）。
    """

    def __init__(self, settings: Settings) -> None:
        """用配置构造底层 WslSandbox 代理。"""
        self._sandbox = WslSandbox(settings)

    @staticmethod
    def list_distros() -> list[str]:
        """列出宿主机上已安装的 WSL 发行版名称。"""
        return WslSandbox.list_distros()

    @staticmethod
    def available(distro: str) -> bool:
        """判断指定 WSL 发行版是否可用。"""
        return WslSandbox.available(distro)

    @property
    def settings(self) -> Settings:
        """转发底层沙箱的配置对象。"""
        return self._sandbox.settings

    @settings.setter
    def settings(self, value: Settings) -> None:
        """更新底层沙箱的配置对象。"""
        self._sandbox.settings = value

    def health(self, *, force: bool = False) -> bool:
        """探测沙箱健康状态；force=True 时绕过缓存强制探活。"""
        return self._sandbox.health(force=force)

    def circuit_state(self) -> str:
        """返回 WSL 熔断器的当前状态（如 closed / open / half-open）。"""
        return self._sandbox.circuit_state()

    def identity(self) -> ShellIdentity:
        """运行用户 + 内核版本（一次调用）。"""
        return _probe.identity(self._sandbox)

    def which(self, name: str) -> str:
        """命令路径；空串表示没装。"""
        return _probe.which(self._sandbox, name)

    def dir_exists(self, path: str) -> bool:
        """判断路径是否存在于沙箱内。"""
        return _probe.dir_exists(self._sandbox, path)

    def ensure_dir(self, path: str) -> str:
        """创建目录并返回 realpath。"""
        return _probe.ensure_dir(self._sandbox, path)


def resolve_workspace(settings: Settings, probe: SandboxProbe) -> str:
    """按配置推导沙箱工作区路径（配置留空时回退到用户 HOME）。"""
    return _resolve_workspace(settings, probe._sandbox)
