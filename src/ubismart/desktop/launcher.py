"""Windows 桌面启动器：配置向导 → 启动 WSL A3 + Windows A2 → 打开 WebView。"""

from __future__ import annotations

import argparse
import hashlib
import html
import logging
import os
import secrets
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

from ubismart.desktop.api import (
    DesktopApi,
    apply_work_area_maximize,
    is_loopback_origin,
    origin_of,
)
from ubismart.desktop.config import (
    LauncherConfig,
    bundled_rootfs,
    logs_dir,
    state_dir,
    webview_storage_dir,
    wsl_install_dir,
)
from ubismart.desktop.setup import run_setup
from ubismart.desktop.supervisor import (
    AgentServer,
    ControlServer,
    HostBrokerProc,
    resolve_agent_port,
    start_agent,
    start_control,
    start_host_broker,
)
from ubismart.desktop.watchdog import WatchTarget, supervise_many
from ubismart.desktop.wsl import distro_exists, import_distro, to_wsl_path
from ubismart.session.workspace_lock import WorkspaceLock

_LOG = logging.getLogger("ubismart.desktop")


def _logging() -> None:
    """初始化文件日志：写入 `<logs_dir>/launcher.log`，UTF-8 编码。"""
    logs_dir().mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(logs_dir() / "launcher.log"),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )


def _parser() -> argparse.ArgumentParser:
    """命令行参数：--setup / --host-mode / --workspace / --host-workspace / --write。"""
    parser = argparse.ArgumentParser(description="UBISmart desktop launcher")
    parser.add_argument("--setup", action="store_true", help="重新运行配置向导")
    parser.add_argument(
        "--host-mode",
        action="store_true",
        help="使用旧的 Windows 宿主模式（不启动 WSL Server）",
    )
    parser.add_argument("--workspace", default="", help="覆盖 WSL 工作区")
    parser.add_argument(
        "--host-workspace",
        default="",
        help="Windows 本地 host 工作区；设置后启动 A2L",
    )
    parser.add_argument("--write", action="store_true", help="允许会话选择写模式")
    return parser


def _icon_path() -> str:
    """窗口图标；PyInstaller 会把 web/static 放到同一相对位置。"""
    candidate = Path(__file__).resolve().parent.parent / "web" / "static" / "icon.ico"
    return str(candidate) if candidate.is_file() else ""


def _cleanup_stale_webview(storage: Path) -> None:
    """结束仍占用本应用配置目录的 WebView2 子进程。

    WebView2 的浏览器进程可能比窗口/启动器晚几秒退出；配置目录被占用时
    下一次启动会卡在初始化。启动前和退出后各清理一次，保证快速重启可用。
    """
    if os.name != "nt":
        return
    needle = str(storage).replace("'", "''")
    script = (
        f"$needle = '{needle}'; "
        "Get-CimInstance Win32_Process -Filter \"Name='msedgewebview2.exe'\" "
        "| Where-Object { $_.CommandLine -and "
        "$_.CommandLine.Contains($needle) } "
        "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
        "-ErrorAction SilentlyContinue }"
    )
    try:
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            capture_output=True,
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001 - 清理失败不应阻止启动
        _LOG.exception("清理残留 WebView2 进程失败")


def _start_gui() -> None:
    """以持久化 WebView2 配置目录启动 GUI。

    pywebview 默认 `private_mode=True`，每次启动都用临时目录，Cookie 与
    localStorage（主题、草稿、登录态）都会丢失。这里改用固定目录。
    """
    import webview

    storage = webview_storage_dir()
    storage.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_webview(storage)
    webview.start(
        icon=_icon_path(),
        private_mode=False,
        storage_path=str(storage),
    )
    time.sleep(1.0)
    _cleanup_stale_webview(storage)


def _restore_resize_border(window: object) -> None:
    """给无边框窗口补回可缩放边框。

    pywebview 的 frameless 会移除 WS_THICKFRAME，随之失去边缘缩放和正确的
    最大化工作区。标题栏仍由页面自绘，这里只恢复样式位和阴影边框。
    """
    if os.name != "nt":
        return
    try:
        import ctypes

        handle = getattr(getattr(window, "native", None), "Handle", None)
        if handle is None:
            return
        hwnd = int(handle.ToInt64())
        user32 = ctypes.windll.user32
        gwl_style = -16
        style = user32.GetWindowLongW(hwnd, gwl_style)
        # WS_THICKFRAME | WS_MAXIMIZEBOX | WS_MINIMIZEBOX
        user32.SetWindowLongW(hwnd, gwl_style, style | 0x00040000 | 0x00010000 | 0x00020000)
        # SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_FRAMECHANGED
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0020)
    except Exception:  # noqa: BLE001 - 样式恢复失败不应阻止窗口显示
        _LOG.exception("恢复无边框窗口缩放边框失败")


def _bring_to_front(window: object) -> None:
    """把窗口提到最前并抢到焦点。

    Windows 不允许后台进程随意抢焦点，用 AttachThreadInput 暂时挂到当前
    前台线程；最后用 TOPMOST→NOTOPMOST 强制重排一次 Z 序。
    """
    if os.name != "nt":
        return
    try:
        import ctypes

        handle = getattr(getattr(window, "native", None), "Handle", None)
        if handle is None:
            return
        hwnd = int(handle.ToInt64())
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        else:
            user32.ShowWindow(hwnd, 5)  # SW_SHOW，保持最大化状态
        foreground = user32.GetForegroundWindow()
        foreground_thread = user32.GetWindowThreadProcessId(foreground, None)
        current_thread = kernel32.GetCurrentThreadId()
        attached = bool(
            foreground_thread and foreground_thread != current_thread
        )
        if attached:
            user32.AttachThreadInput(
                current_thread, foreground_thread, True
            )
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(
                    current_thread, foreground_thread, False
                )
        flags = 0x0001 | 0x0002 | 0x0040  # NOSIZE | NOMOVE | SHOWWINDOW
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, flags)  # HWND_TOPMOST
        user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, flags)  # HWND_NOTOPMOST
    except Exception:  # noqa: BLE001 - 置前失败不应阻止窗口显示
        _LOG.exception("将桌面窗口置前失败")


_FALSEY = {"0", "false", "no", "off"}


def _control_accounts(config: LauncherConfig) -> tuple[bool, str]:
    """桌面 GUI 是否启用账号登录；返回 (enabled, control_db_url)。

    默认开启（只要配置了控制面数据库）；显式 `AGENT_WEB_ACCOUNTS_ENABLED=0`
    可关闭。数据库地址既接受 launcher.json 的 `control_db_url`，也接受项目
    `.env` / 环境变量。
    """
    raw = os.environ.get("AGENT_WEB_ACCOUNTS_ENABLED", "").strip().lower()
    if raw in _FALSEY:
        return False, ""
    db = str(config.control_db_url or "").strip()
    try:
        from ubismart.config import get_settings

        settings = get_settings()
    except Exception:  # noqa: BLE001 - 配置读取失败按未配置处理
        _LOG.exception("读取控制面配置失败；账户登录保持关闭")
        return bool(db), db
    if settings.web_accounts_enabled:
        return True, db or str(settings.control_db_url or "").strip()
    db = db or str(settings.control_db_url or "").strip()
    return bool(db), db


def _start_services(
    steps: dict[str, Callable[[], object]],
) -> dict[str, object]:
    """并行启动互不依赖的服务；任一失败就停掉已经起来的。

    Agent 的健康检查要等 Windows→WSL 的 localhost 转发建立（实测 7–10s），
    控制面并不依赖 A3 已就绪（启动握手失败也会继续，后台会持续探测），
    因此两者并行可以把首屏时间压到接近较短的那个。
    """
    results: dict[str, object] = {}
    errors: dict[str, Exception] = {}
    guard = threading.Lock()

    def run(name: str, step: Callable[[], object]) -> None:
        """在独立线程中执行一个启动步骤，收集结果或异常。"""
        try:
            service = step()
        except Exception as exc:  # noqa: BLE001 - 汇总后统一抛出
            with guard:
                errors[name] = exc
        else:
            with guard:
                results[name] = service

    threads = [
        threading.Thread(
            target=run,
            args=(name, step),
            name=f"start-{name}",
            daemon=True,
        )
        for name, step in steps.items()
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        for service in results.values():
            try:
                service.stop()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001 - 回滚失败不能盖住原始错误
                _LOG.exception("回滚启动中的服务失败")
        raise next(iter(errors.values()))
    return results


def _open_window(
    control: ControlServer,
    agent: AgentServer,
    config: LauncherConfig,
    host_broker: HostBrokerProc | None = None,
) -> None:
    """创建 pywebview 窗口，启动看门狗与关闭清理，最后阻塞在 `_start_gui`。

    窗口只加载 loopback 页面。关闭时并行停止 A2L/控制面/Agent，超时则强制
    结束进程，避免 WebView2 卡死阻塞退出；设置 `AGENT_DESKTOP_SMOKE_CLOSE`
    可在指定秒数后自动关窗，用于自动化冒烟。
    """
    try:
        import webview
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            '未安装桌面依赖。请运行：pip install -e ".[desktop]"'
        ) from exc

    origin = origin_of(control.url)
    if not is_loopback_origin(origin):
        raise RuntimeError(f"桌面窗口只允许加载 loopback 页面：{control.url}")
    window = webview.create_window(
        "UBISmart",
        control.url,
        width=1440,
        height=920,
        min_size=(980, 620),
        # 先以普通窗口创建，shown 后再设置工作区边界并最大化，
        # 避免无边框窗口默认最大化时盖住 Windows 任务栏。
        maximized=False,
        frameless=True,
        easy_drag=False,
        background_color="#0f1117",
        text_select=True,
        zoomable=True,
        confirm_close=False,
        js_api=DesktopApi(config, allowed_origin=origin),
    )

    def on_shown() -> None:
        """窗口显示后修正边框、按工作区最大化并置前。"""
        _LOG.info("桌面窗口已显示")
        _restore_resize_border(window)
        apply_work_area_maximize(window)
        try:
            window.maximize()
        except Exception:  # noqa: BLE001 - 最大化失败保持普通窗口
            _LOG.exception("最大化窗口失败")
        _bring_to_front(window)

    window.events.shown += on_shown

    holder = {
        "agent": agent,
        "control": control,
        "host_broker": host_broker,
    }
    stop_event = threading.Event()
    lock = threading.Lock()

    def _stop_one(name: str, current: object) -> None:
        """尝试优雅停止单个服务，失败只记录不抛出。"""
        try:
            current.stop(timeout=3)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - 关窗不能被清理失败卡死
            _LOG.exception("停止%s失败", name)

    def _force_kill(items: list[tuple[str, object]]) -> None:
        """对仍未退出的服务子进程执行 kill。"""
        for name, current in items:
            proc = getattr(current, "proc", None)
            if proc is None or proc.poll() is not None:
                continue
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                _LOG.exception("强制结束%s失败", name)

    def stop_all() -> None:
        """并行停止 A2L/控制面/Agent，超时后强制结束残留进程。"""
        with lock:
            items = [
                ("A2L", holder["host_broker"]),
                ("控制面", holder["control"]),
                ("Agent Server", holder["agent"]),
            ]
        items = [(name, current) for name, current in items if current is not None]
        # 并行停止；任何一个卡住都不能拖住另外两个。
        threads = []
        for name, current in items:
            thread = threading.Thread(
                target=_stop_one,
                args=(name, current),
                name=f"stop-{name}",
                daemon=True,
            )
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join(timeout=8)
        _force_kill(items)

    shutdown_thread: threading.Thread | None = None

    def on_closing() -> bool:
        """确认后异步清理并放行关窗；返回 False 表示用户取消退出。"""
        nonlocal shutdown_thread
        smoke = float(
            os.environ.get("AGENT_DESKTOP_SMOKE_CLOSE", "0") or 0
        ) > 0
        if not smoke:
            try:
                confirmed = window.create_confirmation_dialog(
                    "退出 UBISmart",
                    "确定退出？正在运行的任务会被取消。",
                )
            except Exception:  # noqa: BLE001 - 对话框失败按确认处理
                confirmed = True
            if not confirmed:
                # 用户取消：不能停服务，也不能强制退出。
                return False
        stop_event.set()
        # 关闭窗口的 UI 线程不能被进程清理阻塞，否则 Windows 会显示“未响应”。
        shutdown_thread = threading.Thread(
            target=stop_all, name="desktop-shutdown", daemon=True
        )
        shutdown_thread.start()

        def force_exit() -> None:
            # WebView2 偶尔卡在退出流程；超过阈值直接结束，释放单实例锁。
            """等待清理线程后强制结束进程，释放单实例锁。"""
            shutdown_thread.join(timeout=20)
            _LOG.warning("桌面清理完成或超时，退出进程")
            os._exit(0)

        threading.Thread(
            target=force_exit, name="desktop-force-exit", daemon=True
        ).start()
        return True

    def restart_agent() -> AgentServer:
        """重启 A3 并复用端口/token，使 A2 的 AGENT_INTERNAL_URL 不变。"""
        # 端口与 token 复用，A2 的 AGENT_INTERNAL_URL 无需变化。
        current = holder["agent"]
        fresh = start_agent(
            config,
            log_path=logs_dir() / "agent.log",
            port=current.port,
            token=current.token,
        )
        with lock:
            holder["agent"] = fresh
        if stop_event.is_set():
            fresh.stop()
        else:
            _LOG.warning("Agent Server 已重启，端口 %s", fresh.port)
        return fresh

    def restart_host_broker() -> HostBrokerProc | None:
        """重启 A2L 并复用端口；未配置 host 工作区时返回 None。"""
        current = holder["host_broker"]
        root = str(config.host_workspace_root or "").strip()
        if not root:
            return None
        fresh = start_host_broker(
            config,
            workspace_root=root,
            workspace_id=(
                config.host_workspace_id
                or "ws-local"
            ),
            root_handle=(
                config.host_root_handle
                or "h_"
                + hashlib.sha256(root.encode("utf-8")).hexdigest()[:16]
            ),
            log_path=logs_dir() / "host-broker.log",
            port=current.port if current is not None else None,
            security_tier=config.host_security_tier,
            allow_write=config.host_allow_write,
            allow_exec=config.host_exec_enabled,
            toolchains=config.host_toolchains,
            snapshot_dir=config.host_snapshot_dir,
            policy_file=config.host_policy_file,
            policy_pubkey=config.host_policy_pubkey,
            policy_pubkey_file=config.host_policy_pubkey_file,
            attestation=config.host_attestation,
            attestation_key=config.host_attestation_key,
        )
        with lock:
            holder["host_broker"] = fresh
        if stop_event.is_set():
            fresh.stop()
        else:
            _LOG.warning("A2L 已重启，端口 %s", fresh.port)
        return fresh

    def restart_control() -> ControlServer:
        """重启 A2 并复用端口/token。"""
        current = holder["control"]
        current_agent = holder["agent"]
        fresh = start_control(
            config,
            agent_port=current_agent.port,
            agent_token=current_agent.token,
            log_path=logs_dir() / "control.log",
            port=current.port,
            token=current.token,
            include_token_in_url=current.include_token_in_url,
        )
        with lock:
            holder["control"] = fresh
        if stop_event.is_set():
            fresh.stop()
        else:
            _LOG.warning("控制面已重启，端口 %s", fresh.port)
        return fresh

    if window is not None:
        window.events.closing += on_closing

    targets = [
        WatchTarget("agent", agent, restart_agent),
        WatchTarget("control", control, restart_control),
    ]
    if host_broker is not None:
        targets.append(
            WatchTarget(
                "host-broker", host_broker, restart_host_broker
            )
        )

    def watchdog() -> None:
        """后台守护各子进程；自动恢复失败只记录日志。"""
        result = supervise_many(targets, stop_event)
        if result.startswith("failed"):
            _LOG.error("桌面服务自动恢复失败：%s", result)

    threading.Thread(
        target=watchdog, name="desktop-watchdog", daemon=True
    ).start()

    # 自动化冒烟：设置 AGENT_DESKTOP_SMOKE_CLOSE 秒后自动关窗。
    smoke_s = float(os.environ.get("AGENT_DESKTOP_SMOKE_CLOSE", "0") or 0)
    if smoke_s > 0:
        def closer() -> None:
            """冒烟用：等待指定秒数后销毁窗口。"""
            time.sleep(smoke_s)
            for candidate in list(webview.windows):
                try:
                    candidate.destroy()
                except Exception:  # noqa: BLE001
                    pass
        threading.Thread(target=closer, daemon=True).start()
    _start_gui()
    # 窗口已经消失，这里只等待后台清理完成后进程再退出。
    if shutdown_thread is not None:
        shutdown_thread.join(timeout=12)
        if shutdown_thread.is_alive():
            with lock:
                items = [
                    ("A2L", holder["host_broker"]),
                    ("控制面", holder["control"]),
                    ("Agent Server", holder["agent"]),
                ]
            _force_kill(
                [(name, current) for name, current in items if current is not None]
            )


def main(argv: list[str] | None = None) -> int:
    """桌面启动器入口：解析参数 → 准备配置 → 启服务 → 打开窗口。

    Returns:
        0 正常；1 向导被取消；2 已有实例占用锁；3 启动失败（已弹错误窗口）。

    Side effects:
        写 `launcher.json`、占用启动器单实例锁、拉起 A2/A3/A2L 子进程。
    """
    args = _parser().parse_args(argv)
    _logging()
    if args.host_mode:
        from ubismart.desktop.bootstrap import run_desktop

        run_desktop()
        return 0

    config = LauncherConfig.load()
    if config is None and not args.setup:
        rootfs = bundled_rootfs()
        if rootfs is not None:
            try:
                if not distro_exists("CodingAgent"):
                    _LOG.info("导入专用 WSL 发行版 %s", rootfs)
                    import_distro(
                        "CodingAgent",
                        str(wsl_install_dir()),
                        str(rootfs),
                    )
                config = LauncherConfig(
                    distro="CodingAgent",
                    workspace=(
                        "/home/agent/.coding-agent/workspaces/default"
                    ),
                    python="/opt/coding-agent/venv/bin/python",
                )
                config.save()
            except Exception:  # noqa: BLE001 - 回退到手动向导
                _LOG.exception("导入专用 WSL 发行版失败，回退到向导")
                config = None
    if config is None or args.setup:
        try:
            config = run_setup()
        except Exception as exc:  # noqa: BLE001 - 向导失败要可读
            _LOG.exception("配置向导失败")
            raise RuntimeError(f"配置向导失败：{exc}") from exc
        if config is None:
            return 1
        config.save()

    changed = False
    if args.workspace:
        config.workspace = to_wsl_path(args.workspace)
        changed = True
    if args.write:
        config.allow_write = True
        changed = True
    if args.host_workspace:
        config.host_workspace_root = str(args.host_workspace)
        changed = True
    if changed:
        config.save()

    host_root = str(config.host_workspace_root or "").strip()
    host_workspace_id = config.host_workspace_id or "ws-local"
    host_root_handle = (
        config.host_root_handle
        or (
            "h_"
            + hashlib.sha256(host_root.encode("utf-8")).hexdigest()[:16]
            if host_root
            else ""
        )
    )
    host_a2l_id = "a2l-local"
    host_env: dict[str, str] = {}
    if host_root:
        try:
            control_port = int(
                os.environ.get("AGENT_DESKTOP_CONTROL_PORT", "8780")
                or 8780
            )
        except ValueError:
            control_port = 8780
        consent_token = secrets.token_urlsafe(24)
        host_env = {
            "AGENT_HOST_BROKER_ENABLED": "1",
            # 本机工作区必须走注册表：裸路径无法映射到 A2L 的 root_handle，
            # 否则前端选了文件夹、A3 仍会落到启动时的默认目录。
            "AGENT_WORKSPACE_REGISTRY": "1",
            "AGENT_WORKSPACE_KIND_DEFAULT": "host",
            "AGENT_HOST_WORKSPACE_ID": host_workspace_id,
            "AGENT_HOST_ROOT_HANDLE": host_root_handle,
            "AGENT_HOST_A2L_ID": host_a2l_id,
            # 授权请求走 A2 的聊天界面，不再弹独立的本机窗口。
            "AGENT_CONSENT_URL": f"http://127.0.0.1:{control_port}",
            "AGENT_CONSENT_TOKEN": consent_token,
            "AGENT_HOST_BROKER_ALLOW_WRITE": (
                "1" if config.host_allow_write else "0"
            ),
            "AGENT_HOST_BROKER_EXEC_ENABLED": (
                "1" if config.host_exec_enabled else "0"
            ),
            "AGENT_HOST_BROKER_TOOLCHAINS": config.host_toolchains,
            "AGENT_HOST_SNAPSHOT_DIR": config.host_snapshot_dir,
            "AGENT_HOST_BROKER_DEVICE_REGISTRY": (
                config.host_device_registry
            ),
            "AGENT_HOST_BROKER_DEVICE_POLICY": config.host_device_policy,
        }
        # _agent_env 读取进程环境；显式设置，保证 A3 启动监听。
        os.environ.update(host_env)

    lock = WorkspaceLock(state_dir(), "desktop-launcher")
    if not lock.acquire():
        _LOG.error("已有 UBISmart 实例在运行")
        return 2
    try:
        # 账号登录默认开启：只要配置了控制面数据库就走 local-session。
        accounts_enabled, control_db_url = _control_accounts(config)
        if accounts_enabled:
            os.environ["AGENT_WEB_ACCOUNTS_ENABLED"] = "1"
            if control_db_url:
                os.environ.setdefault(
                    "AGENT_CONTROL_DB_URL", control_db_url
                )
            try:
                from ubismart.config import get_settings

                migrate_url = str(
                    get_settings().control_db_migrate_url or ""
                ).strip()
            except Exception:  # noqa: BLE001 - 配置读取失败时按未配置处理
                migrate_url = ""
            if migrate_url:
                os.environ.setdefault(
                    "AGENT_CONTROL_DB_MIGRATE_URL", migrate_url
                )
            _LOG.info("GUI 账号登录已启用（控制面数据库）")
        else:
            _LOG.warning("未配置控制面数据库，GUI 账号登录未启用")
        # 端口和 token 提前生成，控制面无需等 A3 握手完成就能启动。
        agent_port = resolve_agent_port()
        agent_token = secrets.token_urlsafe(32)
        steps: dict[str, Callable[[], object]] = {
            "agent": lambda: start_agent(
                config,
                log_path=logs_dir() / "agent.log",
                port=agent_port,
                token=agent_token,
            ),
            "control": lambda: start_control(
                config,
                agent_port=agent_port,
                agent_token=agent_token,
                log_path=logs_dir() / "control.log",
                extra_env=host_env,
                include_token_in_url=not accounts_enabled,
            ),
        }
        if host_root:
            steps["host_broker"] = lambda: start_host_broker(
                config,
                workspace_root=host_root,
                workspace_id=host_workspace_id,
                root_handle=host_root_handle,
                log_path=logs_dir() / "host-broker.log",
                security_tier=config.host_security_tier,
                allow_write=config.host_allow_write,
                allow_exec=config.host_exec_enabled,
                toolchains=config.host_toolchains,
                snapshot_dir=config.host_snapshot_dir,
                policy_file=config.host_policy_file,
                policy_pubkey=config.host_policy_pubkey,
                policy_pubkey_file=config.host_policy_pubkey_file,
                attestation=config.host_attestation,
                attestation_key=config.host_attestation_key,
            )
        services = _start_services(steps)
        agent = cast(AgentServer, services["agent"])
        control = cast(ControlServer, services["control"])
        host_broker = cast(
            HostBrokerProc | None, services.get("host_broker")
        )
        _LOG.info("agent server started on %s", agent.port)
        _LOG.info("control plane started on %s", control.port)
        if host_broker is not None:
            _LOG.info("A2L started on %s", host_broker.port)
        if host_broker is None:
            _open_window(control, agent, config)
        else:
            _open_window(control, agent, config, host_broker)
        return 0
    except Exception as exc:  # noqa: BLE001 - 启动失败要写日志并返回非零
        _LOG.exception("桌面启动失败")
        try:
            import webview

            webview.create_window(
                "UBISmart 启动失败",
                html=(
                    "<h3>UBISmart 启动失败</h3>"
                    f"<pre>{html.escape(type(exc).__name__ + ': ' + str(exc))}</pre>"
                    f"<p>日志：{html.escape(str(logs_dir() / 'launcher.log'))}</p>"
                ),
                width=720,
                height=420,
            )
            _start_gui()
        except Exception:  # noqa: BLE001
            pass
        return 3
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
