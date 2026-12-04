"""pywebview 与 Web UI 之间的桌面桥（Phase 3）。

只暴露三个动作：选文件夹、在 VS Code 打开、把 `/mnt` 工作区复制到 WSL 原生
目录。所有参数都按列表传给子进程，不拼 shell。
"""

from __future__ import annotations

import functools
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import uuid
import webbrowser
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

from ubismart.desktop.config import LauncherConfig
from ubismart.desktop.wsl import home, run, to_wsl_path

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_LOG = logging.getLogger(__name__)


def _text(raw: bytes) -> str:
    """把子进程字节输出按 UTF-8 容错解码并去掉首尾空白。"""
    return raw.decode("utf-8", errors="replace").strip()


def _host_target(
    root: str, relative_path: str
) -> tuple[Path | None, dict | None]:
    """把本机工作区内的相对路径解析成绝对路径。

    拒绝绝对路径与 `..`，并用 resolve 后的再次包含判断挡住符号链接逃逸。
    """
    root_text = str(root or "").strip()
    rel_text = str(relative_path or "").strip().replace("\\", "/")
    if not root_text or not os.path.isabs(root_text):
        return None, {"ok": False, "error": "工作区必须是本机绝对路径"}
    rel = Path(rel_text)
    if rel.is_absolute() or ".." in rel.parts:
        return None, {"ok": False, "error": "路径必须位于工作区内"}
    root_path = Path(root_text).expanduser().resolve()
    target = (root_path / rel).resolve()
    try:
        target.relative_to(root_path)
    except ValueError:
        return None, {"ok": False, "error": "路径必须位于工作区内"}
    if not target.exists():
        return None, {"ok": False, "error": "文件不存在"}
    return target, None


def origin_of(url: str) -> str:
    """提取 `scheme://host[:port]` 形式的来源；非法或非 http(s) 返回空串。"""
    parsed = urlparse(str(url or ""))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def is_loopback_origin(origin: str) -> bool:
    """判断来源是否为本机 loopback（127.0.0.1 / localhost / ::1）。"""
    parsed = urlparse(str(origin or ""))
    return parsed.scheme in {"http", "https"} and (
        (parsed.hostname or "").lower() in _LOOPBACK_HOSTS
    )


def _requires_trust(denied):
    """装饰 `DesktopApi` 方法，要求调用来源可信，否则返回 `denied`。

    `denied` 可以是常量结果，也可以是返回结果的零参可调用对象。拒绝时会
    记录一条 warning（含期望来源与实际来源），便于排查来源不匹配。
    """

    def decorate(function):
        """包装目标方法：来源不可信时记录警告并返回拒绝结果。"""
        @functools.wraps(function)
        def wrapper(self, *args, **kwargs):
            """校验来源后调用原方法，否则返回 denied。"""
            if not self._trusted():
                _LOG.warning(
                    "桌面桥拒绝 %s：allowed=%s actual=%s",
                    function.__name__,
                    self.allowed_origin or "(empty)",
                    self._current_origin() or "(unknown)",
                )
                return denied() if callable(denied) else denied
            return function(self, *args, **kwargs)

        return wrapper

    return decorate


_DENIED = {
    "ok": False,
    "error": "桌面桥拒绝：当前页面来源不可信",
}


def _active_window():
    """返回第一个 pywebview 窗口；窗口未创建/已销毁时返回 None。"""
    try:
        import webview

        return webview.windows[0] if webview.windows else None
    except Exception:  # noqa: BLE001 - 桥接调用可能在窗口销毁后到达
        return None


def _window_handle(window) -> int | None:
    """取窗口原生 HWND 并转为 int；非 Windows 或已销毁返回 None。"""
    try:
        handle = getattr(getattr(window, "native", None), "Handle", None)
        if handle is None:
            return None
        return int(handle.ToInt64())
    except Exception:  # noqa: BLE001 - 原生句柄不可用时按无句柄处理
        return None


def _run_on_ui_thread(window, function):
    """在 WinForms UI 线程执行对话框。

    pywebview 6 的 js_api 回调运行在独立线程；WinForms 的文件对话框必须
    在 UI 线程创建，否则会立刻返回 None（对话框不会显示）。
    """
    native = getattr(window, "native", None)
    if native is None or not getattr(native, "InvokeRequired", False):
        return function()
    outcome: dict[str, object] = {}

    def runner() -> None:
        """在 UI 线程执行实际函数，把结果或异常带回调用线程。"""
        try:
            outcome["value"] = function()
        except Exception as exc:  # noqa: BLE001 - 抛回调用方
            outcome["error"] = exc

    import clr  # noqa: F401 - 确保 pythonnet 已初始化
    from System import Action

    native.Invoke(Action(runner))
    error = outcome.get("error")
    if error is not None:
        raise error  # type: ignore[misc]
    return outcome.get("value")


def window_is_maximized(window) -> bool:
    """返回窗口当前是否最大化。"""
    return _window_maximized(window)


def apply_work_area_maximize(window) -> bool:
    """让无边框窗口最大化时只占工作区，不遮住 Windows 任务栏。"""

    def install() -> bool:
        """Windows 上把最大化边界设为当前屏幕工作区；不可用时返回 False。"""
        if os.name != "nt":
            return False
        native = getattr(window, "native", None)
        handle = getattr(native, "Handle", None)
        if native is None or handle is None:
            return False
        try:
            import clr  # noqa: F401 - 确保 pythonnet 已初始化
            from System.Windows.Forms import Screen

            native.MaximizedBounds = Screen.FromHandle(handle).WorkingArea
            return True
        except Exception:  # noqa: BLE001 - 失败时保持 pywebview 默认行为
            _LOG.exception("设置最大化工作区失败")
            return False

    try:
        return bool(_run_on_ui_thread(window, install))
    except Exception:  # noqa: BLE001
        return False


def _window_maximized(window) -> bool:
    """Windows 优先用 IsZoomed 判断；否则退回 .NET 的 WindowState 字符串。"""
    if sys.platform == "win32":
        try:
            import ctypes

            handle = getattr(getattr(window, "native", None), "Handle", None)
            if handle is not None:
                return bool(ctypes.windll.user32.IsZoomed(int(handle.ToInt64())))
        except Exception:  # noqa: BLE001 - 取不到原生句柄时退回 .NET 状态
            pass
    try:
        return "Maximized" in str(window.native.WindowState)
    except Exception:  # noqa: BLE001
        return False


class DesktopApi:
    """pywebview `js_api` 暴露给前端的桌面桥。

    每个公开方法都先经 `_requires_trust` 校验页面来源；子进程一律按参数
    列表启动，不拼 shell。`_copies` 记录后台复制任务状态，`_lock` 保护它。
    """

    def __init__(
        self,
        config: LauncherConfig,
        *,
        allowed_origin: str = "",
        origin_provider: Callable[[], str] | None = None,
    ) -> None:
        """保存启动配置、可信来源与复制任务状态。"""
        self.config = config
        self.allowed_origin = origin_of(allowed_origin)
        self._origin_provider = origin_provider
        self._copies: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _current_origin(self) -> str:
        """取当前页面来源；无法证明时返回空串（fail closed）。"""
        if self._origin_provider is not None:
            return origin_of(self._origin_provider())
        try:
            import webview

            window = webview.windows[0]
            getter = getattr(window, "get_current_url", None)
            if not callable(getter):
                return ""
            return origin_of(str(getter() or ""))
        except Exception:  # noqa: BLE001 - 无法证明来源时 fail closed
            return ""

    def _trusted(self) -> bool:
        """期望来源必须是 loopback，且与当前页面来源完全一致。"""
        expected = origin_of(self.allowed_origin)
        if not expected or not is_loopback_origin(expected):
            return False
        return self._current_origin() == expected

    @_requires_trust(lambda: "")
    def pick_folder(self) -> str:
        """打开 Windows 原生文件夹选择器，返回 WSL 路径。"""
        try:
            import webview

            window = webview.windows[0]
            picked = _run_on_ui_thread(
                window,
                lambda: window.create_file_dialog(webview.FileDialog.FOLDER),
            )
            if picked:
                return to_wsl_path(picked[0])
        except Exception:  # noqa: BLE001 - 对话框失败按“未选择”处理
            _LOG.exception("打开文件夹选择器失败")
        return ""

    @_requires_trust(
        lambda: {"ok": False, "roots": {}, "error": "当前页面来源不可信"}
    )
    def host_workspace_paths(self) -> dict:
        """返回本机工作区 id → 绝对路径。

        路径只保存在 A2L 的本地映射库里；A2 按设计不持有本机路径。
        前端通过桌面桥拿到映射，用于在会话窗口显示当前文件夹。
        """
        try:
            from ubismart.host_broker.store import (
                WorkspaceRootStore,
                default_store_path,
            )

            roots = WorkspaceRootStore(default_store_path()).load()
        except Exception as exc:  # noqa: BLE001 - 读不到时只影响展示
            return {
                "ok": False,
                "roots": {},
                "error": f"{type(exc).__name__}: {exc}",
            }
        return {"ok": True, "roots": roots}

    @_requires_trust(_DENIED)
    def open_in_vscode(self, path: str) -> dict:
        """用 VS Code Remote-WSL 打开发行版内的绝对路径。"""
        target = str(path or "").strip()
        if not target.startswith("/"):
            return {"ok": False, "error": "需要 WSL 绝对路径"}
        code = shutil.which("code") or shutil.which("code.cmd")
        if not code:
            return {
                "ok": False,
                "error": "未找到 VS Code 的 code 命令；请确认已安装并加入 PATH",
            }
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            subprocess.Popen(  # noqa: S603 - 列表参数，无 shell
                [
                    code,
                    "--remote",
                    f"wsl+{self.config.distro}",
                    target,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        except OSError as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True, "target": target}

    @_requires_trust(_DENIED)
    def open_host_in_vscode(self, root: str, relative_path: str = "") -> dict:
        """在 VS Code 打开本机工作区内的文件。"""
        target, error = _host_target(root, relative_path)
        if error is not None:
            return error
        code = shutil.which("code") or shutil.which("code.cmd")
        if not code:
            return {
                "ok": False,
                "error": "未找到 VS Code 的 code 命令；请确认已安装并加入 PATH",
            }
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            subprocess.Popen(  # noqa: S603 - 列表参数，无 shell
                [code, str(target)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        except OSError as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True, "target": str(target)}

    @_requires_trust(_DENIED)
    def reveal_in_explorer(self, root: str, relative_path: str = "") -> dict:
        """在系统文件管理器中定位本机工作区内的文件。"""
        target, error = _host_target(root, relative_path)
        if error is not None:
            return error
        if os.name == "nt":
            args = ["explorer.exe", f"/select,{target}"]
            flags = 0
        elif sys.platform == "darwin":
            args = ["open", "-R", str(target)]
            flags = 0
        else:
            folder = target if target.is_dir() else target.parent
            args = ["xdg-open", str(folder)]
            flags = 0
        try:
            subprocess.Popen(  # noqa: S603 - 列表参数，无 shell
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        except OSError as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True, "target": str(target)}

    @_requires_trust(_DENIED)
    def copy_to_wsl(self, source: str, name: str = "") -> dict:
        """把 `/mnt/...` 工作区复制到 `~/.coding-agent/workspaces/<name>`。"""
        src = to_wsl_path(str(source or "").strip()).rstrip("/")
        if not src.startswith("/mnt/"):
            return {
                "ok": False,
                "error": "只支持从 Windows 盘（/mnt/...）复制到 WSL 原生目录",
            }
        safe = str(name or Path(src).name or "").strip()
        if not _NAME_RE.match(safe) or safe in {".", ".."}:
            return {"ok": False, "error": "目标名称只允许字母、数字、_ . -（1–64）"}
        try:
            root = home(self.config.distro)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"无法读取 WSL HOME：{exc}"}
        dest = f"{root}/.coding-agent/workspaces/{safe}"
        check = run(
            self.config.distro,
            f"test -e {shlex.quote(src)} && echo SRC; "
            f"test -e {shlex.quote(dest)} && echo DEST; true",
        )
        marks = set(_text(check.stdout).splitlines())
        if "SRC" not in marks:
            return {"ok": False, "error": f"源目录不存在：{src}"}
        if "DEST" in marks:
            return {"ok": False, "error": f"目标已存在，未覆盖：{dest}"}

        job_id = uuid.uuid4().hex[:12]
        with self._lock:
            self._copies[job_id] = {
                "state": "running",
                "source": src,
                "target": dest,
                "error": "",
            }

        def worker() -> None:
            """后台执行 WSL 目录复制并更新任务状态。"""
            status = {"state": "error", "error": ""}
            try:
                make = run(
                    self.config.distro,
                    f"mkdir -p {shlex.quote(dest.rsplit('/', 1)[0])}",
                )
                if make.returncode != 0:
                    raise RuntimeError(_text(make.stderr) or "无法创建目标目录")
                flags = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    if os.name == "nt"
                    else 0
                )
                proc = subprocess.run(  # noqa: S603 - 列表参数，无 shell
                    [
                        "wsl.exe",
                        "-d",
                        self.config.distro,
                        "--",
                        "cp",
                        "-a",
                        "--",
                        src,
                        dest,
                    ],
                    capture_output=True,
                    timeout=3600,
                    check=False,
                    creationflags=flags,
                )
                if proc.returncode == 0:
                    status = {"state": "done", "error": ""}
                else:
                    detail = _text(proc.stderr) or _text(proc.stdout)
                    status = {
                        "state": "error",
                        "error": detail or f"cp 退出码 {proc.returncode}",
                    }
            except Exception as exc:  # noqa: BLE001 - 后台失败要回报给 UI
                status = {"state": "error", "error": f"{type(exc).__name__}: {exc}"}
            with self._lock:
                self._copies[job_id].update(status)

        threading.Thread(
            target=worker, name=f"copy-workspace-{job_id}", daemon=True
        ).start()
        return {"ok": True, "job_id": job_id, "target": dest}

    @_requires_trust(
        lambda: {"state": "denied", "error": "当前页面来源不可信"}
    )
    def copy_status(self, job_id: str) -> dict:
        """查询 `copy_to_wsl` 后台任务状态（running/done/error/unknown）。"""
        with self._lock:
            status = self._copies.get(str(job_id or ""))
            if status is None:
                return {"state": "unknown", "error": ""}
            return dict(status)

    @_requires_trust(_DENIED)
    def collect_diagnostics(self) -> dict:
        """生成诊断 zip；返回其路径或可读错误。"""
        try:
            from ubismart.desktop.diagnostics import (
                collect_diagnostics,
            )

            path = collect_diagnostics(self.config)
        except Exception as exc:  # noqa: BLE001 - 诊断失败要可读返回
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True, "path": str(path)}

    @_requires_trust(_DENIED)
    def reveal_diagnostics(self, path: str) -> dict:
        """在资源管理器中选中诊断包；只允许 app_home 下的文件。"""
        from ubismart.desktop.config import app_home

        target = Path(str(path or "")).resolve()
        try:
            target.relative_to(app_home().resolve())
        except ValueError:
            return {"ok": False, "error": "只允许打开应用数据目录内的文件"}
        if not target.is_file():
            return {"ok": False, "error": "诊断包不存在"}
        try:
            subprocess.Popen(  # noqa: S603, S607 - explorer 是系统命令
                ["explorer", "/select,", str(target)]
            )
        except OSError as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True}

    @_requires_trust(_DENIED)
    def check_update(self) -> dict:
        """按 `AGENT_UPDATE_MANIFEST_URL` 检查更新；未配置时返回 configured=False。"""
        from ubismart.desktop.update import (
            check_update,
            manifest_url,
        )

        url = manifest_url()
        if not url:
            return {
                "configured": False,
                "ok": True,
                "available": False,
                "message": "未配置 AGENT_UPDATE_MANIFEST_URL",
            }
        from ubismart import __version__

        return check_update(__version__, url)

    @_requires_trust(_DENIED)
    def open_url(self, url: str) -> dict:
        """用系统默认浏览器打开 http(s) 链接；其它 scheme 一律拒绝。"""
        parsed = urlparse(str(url or ""))
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return {"ok": False, "error": "只允许打开 http(s) 链接"}
        try:
            webbrowser.open(str(url))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True}

    @_requires_trust(_DENIED)
    def window_start_drag(self) -> dict:
        """用原生标题栏拖动窗口。

        前端自己发 mousedown 时调用；比 pywebview 的 JS move 更可靠——
        后者在最大化窗口上不会产生移动，也无法触发 Windows 的贴边分屏。
        """
        if os.name != "nt":
            return {"ok": False, "error": "仅 Windows 支持窗口拖动"}
        window = _active_window()
        if window is None:
            return {"ok": False, "error": "窗口尚未就绪"}
        hwnd = _window_handle(window)
        if hwnd is None:
            return {"ok": False, "error": "无法获取窗口句柄"}
        try:
            import ctypes

            user32 = ctypes.windll.user32

            def drag() -> None:
                # 必须和 WebView2 在同一个 UI 线程：ReleaseCapture 只能由
                # 持有鼠标捕获的线程调用，否则原生拖动循环收不到鼠标事件。
                """释放鼠标捕获并触发原生窗口拖动（必须在 UI 线程）。"""
                user32.ReleaseCapture()
                user32.SendMessageW(hwnd, 0x00A1, 0x0002, 0)

            _run_on_ui_thread(window, drag)
        except Exception as exc:  # noqa: BLE001 - 拖动失败要可读返回
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True}

    @_requires_trust(_DENIED)
    def window_state(self) -> dict:
        """返回自绘标题栏需要的窗口状态。"""
        window = _active_window()
        if window is None:
            return {"ok": False, "error": "窗口尚未就绪", "maximized": False}
        return {"ok": True, "maximized": _window_maximized(window)}

    @_requires_trust(_DENIED)
    def window_minimize(self) -> dict:
        """最小化窗口（自绘标题栏按钮调用）。"""
        window = _active_window()
        if window is None:
            return {"ok": False, "error": "窗口尚未就绪"}
        window.minimize()
        return {"ok": True, "maximized": False}

    @_requires_trust(_DENIED)
    def window_toggle_maximize(self) -> dict:
        """在最大化与还原之间切换；最大化前先限定到工作区。"""
        window = _active_window()
        if window is None:
            return {"ok": False, "error": "窗口尚未就绪", "maximized": False}
        maximized = _window_maximized(window)
        if maximized:
            window.restore()
        else:
            apply_work_area_maximize(window)
            window.maximize()
        return {"ok": True, "maximized": not maximized}

    @_requires_trust(_DENIED)
    def window_close(self) -> dict:
        """销毁窗口，触发启动器的关闭与清理流程。"""
        window = _active_window()
        if window is None:
            return {"ok": False, "error": "窗口尚未就绪"}
        window.destroy()
        return {"ok": True}
