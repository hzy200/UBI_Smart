"""Windows 薄客户端的本地配置与路径。"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path, PureWindowsPath


def app_home() -> Path:
    """应用数据根目录：`%LOCALAPPDATA%/CodingAgent`（缺省回落到用户目录）。"""
    base = os.environ.get("LOCALAPPDATA") or str(
        Path.home() / "AppData" / "Local"
    )
    return Path(base) / "CodingAgent"


def config_path() -> Path:
    """启动器配置文件（`launcher.json`）路径。"""
    return app_home() / "launcher.json"


def logs_dir() -> Path:
    """日志目录（`launcher.log` / `agent.log` / `control.log` 等）。"""
    return app_home() / "logs"


def state_dir() -> Path:
    """运行时状态目录，也承载启动器单实例锁。"""
    return app_home() / "state"


def webview_storage_dir() -> Path:
    """WebView2 用户数据目录；Cookie/localStorage 在这里持久化。"""
    return app_home() / "webview"


def wsl_install_dir() -> Path:
    """专用 WSL 发行版的落盘目录（`wsl --import` 的目标）。"""
    return app_home() / "wsl" / "CodingAgent"


def bundled_rootfs() -> Path | None:
    """安装包内的专用 WSL 发行版 rootfs（有则优先使用）。

    查找顺序：`CODING_AGENT_WSL_ROOTFS` 环境变量 → 可执行文件旁的
    `wsl/CodingAgent-rootfs.tar`（PyInstaller onedir 布局）→ 源码树
    `packaging/wsl/CodingAgent-rootfs.tar`。首个存在的文件被采用，都没有
    则返回 None。
    """
    env = os.environ.get("CODING_AGENT_WSL_ROOTFS", "").strip()
    candidates = []
    if env:
        candidates.append(Path(env))
    candidates.append(
        Path(sys.executable).resolve().parent
        / "wsl"
        / "CodingAgent-rootfs.tar"
    )
    candidates.append(
        Path(__file__).resolve().parents[3]
        / "packaging"
        / "wsl"
        / "CodingAgent-rootfs.tar"
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


@dataclass
class LauncherConfig:
    """桌面启动器持久化配置（`launcher.json`）。

    `distro`/`workspace`/`python` 是 WSL 侧运行参数；`host_*` 字段驱动 A2L
    宿主工作区；`control_db_url` 指向 A2 控制面数据库。旧 `workspace` 字段
    保留以兼容历史配置，`workspace_id` 与 `recent_workspaces` 对应 RFC-0001
    的工作区注册表。
    """

    distro: str = "Ubuntu"
    workspace: str = ""
    python: str = ""
    allow_write: bool = False
    # RFC-0001：当前工作区与最近打开列表；旧 `workspace` 字段继续兼容。
    workspace_id: str = ""
    recent_workspaces: list[str] = field(default_factory=list)
    # M4：A2 控制面数据库；空 = 继续用 gui-sessions.json。
    # 例：mysql+pymysql://user:pass@127.0.0.1:3306/coding_agent
    control_db_url: str = ""
    # A2L host 工作区（Windows 本地路径）；空 = 不启动 A2L。
    host_workspace_root: str = ""
    host_workspace_id: str = ""
    host_root_handle: str = ""
    host_security_tier: str = "lowpriv"
    host_allow_write: bool = False
    host_exec_enabled: bool = False
    host_toolchains: str = ""
    host_snapshot_dir: str = ""
    host_policy_file: str = ""
    host_policy_pubkey: str = ""
    host_policy_pubkey_file: str = ""
    host_attestation: str = "off"
    host_attestation_key: str = ""
    host_device_registry: str = ""
    host_device_policy: str = "off"

    @classmethod
    def load(cls) -> LauncherConfig | None:
        """读取 `launcher.json`。

        Returns:
            解析成功的配置；文件不存在、不可读、不是 JSON 对象或解析失败时
            返回 None（不抛异常），由调用方决定回退到向导。
        """
        path = config_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        recent = data.get("recent_workspaces")
        return cls(
            distro=str(data.get("distro") or "Ubuntu"),
            workspace=str(data.get("workspace") or ""),
            python=str(data.get("python") or ""),
            allow_write=bool(data.get("allow_write", False)),
            workspace_id=str(data.get("workspace_id") or ""),
            recent_workspaces=(
                [str(item) for item in recent if item]
                if isinstance(recent, list)
                else []
            ),
            control_db_url=str(data.get("control_db_url") or "").strip(),
            host_workspace_root=str(
                data.get("host_workspace_root") or ""
            ).strip(),
            host_workspace_id=str(
                data.get("host_workspace_id") or ""
            ).strip(),
            host_root_handle=str(
                data.get("host_root_handle") or ""
            ).strip(),
            host_security_tier=str(
                data.get("host_security_tier") or "lowpriv"
            ).strip(),
            host_allow_write=bool(data.get("host_allow_write", False)),
            host_exec_enabled=bool(
                data.get("host_exec_enabled", False)
            ),
            host_toolchains=str(
                data.get("host_toolchains") or ""
            ).strip(),
            host_snapshot_dir=str(
                data.get("host_snapshot_dir") or ""
            ).strip(),
            host_policy_file=str(
                data.get("host_policy_file") or ""
            ).strip(),
            host_policy_pubkey=str(
                data.get("host_policy_pubkey") or ""
            ).strip(),
            host_policy_pubkey_file=str(
                data.get("host_policy_pubkey_file") or ""
            ).strip(),
            host_attestation=str(
                data.get("host_attestation") or "off"
            ).strip(),
            host_attestation_key=str(
                data.get("host_attestation_key") or ""
            ).strip(),
            host_device_registry=str(
                data.get("host_device_registry") or ""
            ).strip(),
            host_device_policy=str(
                data.get("host_device_policy") or "off"
            ).strip(),
        )

    def save(self) -> None:
        """把当前配置写回 `launcher.json`（自动创建父目录，UTF-8、缩进 JSON）。"""
        path = config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def validate(self) -> list[str]:
        """校验必填项，返回人类可读的问题列表；空列表表示通过。

        只做路径形态检查（WSL 侧要求 `/` 开头，host 侧要求 Windows 绝对
        路径），不探测这些路径是否真实存在。
        """
        problems: list[str] = []
        if not self.distro.strip():
            problems.append("未选择 WSL 发行版")
        if not self.workspace.strip().startswith("/"):
            problems.append("工作区必须是 WSL 内的绝对路径")
        if not self.python.strip().startswith("/"):
            problems.append("Python 必须是 WSL 内的绝对路径")
        if self.host_workspace_root and not PureWindowsPath(
            self.host_workspace_root
        ).is_absolute():
            problems.append("host 工作区必须是 Windows 绝对路径")
        return problems
