"""桌面入口的无头覆盖：参数、配置、启动失败与向导分支（GUI 仍手测）。"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

from ubismart.desktop import launcher, setup
from ubismart.desktop.config import LauncherConfig


class _FakeLock:
    """单实例锁替身：记录实例与获取/释放状态，可被改成获取失败。"""

    instances: list[_FakeLock] = []

    def __init__(self, directory: Any, name: str) -> None:
        """保存锁参数并初始化获取/释放状态。"""
        self.directory = directory
        self.name = name
        self.acquired = True
        self.released = False
        _FakeLock.instances.append(self)

    def acquire(self) -> bool:
        """按预置状态返回是否获取成功。"""
        return self.acquired

    def release(self) -> None:
        """标记锁已释放。"""
        self.released = True


class _Server:
    """服务器替身：记录端口/token，并可在 stop 时标记已停止。"""

    def __init__(self, port: int = 41000, token: str = "tok") -> None:
        """保存端口与 token，并初始化停止标记。"""
        self.port = port
        self.token = token
        self.stopped = False

    def stop(self) -> None:
        """标记服务器已停止。"""
        self.stopped = True


def _fake_webview() -> types.ModuleType:
    """构造一个无副作用的 pywebview 模块替身，供无头测试注入。"""
    module = types.ModuleType("webview")
    module.windows = []
    module.FileDialog = types.SimpleNamespace(FOLDER="folder")
    module.create_window = lambda *a, **k: None
    module.start = lambda *a, **k: None
    return module


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    """把桌面启动所需的锁/webview/配置/日志都换成替身，隔离真实窗口与文件。"""
    _FakeLock.instances.clear()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setitem(sys.modules, "webview", _fake_webview())
    monkeypatch.setattr(launcher, "WorkspaceLock", _FakeLock)
    monkeypatch.setattr(launcher, "_logging", lambda: None)
    config = LauncherConfig(
        distro="Ubuntu", workspace="/home/me/ws", python="/home/me/py"
    )
    monkeypatch.setattr(LauncherConfig, "load", classmethod(lambda cls: config))
    saved: list[LauncherConfig] = []
    monkeypatch.setattr(LauncherConfig, "save", lambda self: saved.append(self))
    return types.SimpleNamespace(config=config, saved=saved, monkeypatch=monkeypatch)


def test_parser_defaults_and_flags() -> None:
    """命令行解析的默认值与显式开关（setup/write/workspace）解析正确。"""
    parser = launcher._parser()
    args = parser.parse_args([])
    assert args.setup is False and args.host_mode is False
    assert args.workspace == "" and args.write is False
    args = parser.parse_args(["--setup", "--write", "--workspace", "D:/ws"])
    assert args.setup and args.write and args.workspace == "D:/ws"


def test_logging_creates_log_file(monkeypatch, tmp_path) -> None:
    """初始化日志时会创建日志目录（basicConfig 被替身化，不真正输出）。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(launcher.logging, "basicConfig", lambda **kwargs: None)
    launcher._logging()
    assert (tmp_path / "CodingAgent" / "logs").is_dir()


def test_host_mode_delegates_to_bootstrap(desktop) -> None:
    """--host-mode 直接转交 bootstrap.run_desktop，并以 0 退出。"""
    called: list[bool] = []
    desktop.monkeypatch.setattr(
        "ubismart.desktop.bootstrap.run_desktop", lambda: called.append(True)
    )
    assert launcher.main(["--host-mode"]) == 0
    assert called == [True]


def test_setup_cancel_returns_one(desktop) -> None:
    """用户取消配置向导（run_setup 返回 None）时退出码为 1。"""
    desktop.monkeypatch.setattr(launcher, "run_setup", lambda: None)
    assert launcher.main(["--setup"]) == 1


def test_setup_error_is_wrapped(desktop) -> None:
    """向导内部异常被包装为带「配置向导失败」提示的 RuntimeError 抛出。"""

    def boom():
        """模拟配置向导抛错。"""
        raise RuntimeError("cancelled")

    desktop.monkeypatch.setattr(launcher, "run_setup", boom)
    with pytest.raises(RuntimeError, match="配置向导失败"):
        launcher.main(["--setup"])


def test_missing_config_without_setup_runs_wizard(desktop) -> None:
    """没有配置且没有内置 rootfs 时自动运行向导，并保存向导返回的配置。"""
    desktop.monkeypatch.setattr(
        LauncherConfig, "load", classmethod(lambda cls: None)
    )
    desktop.monkeypatch.setattr(launcher, "bundled_rootfs", lambda: None)
    wizard = LauncherConfig(
        distro="Ubuntu", workspace="/home/u/ws", python="/home/u/py"
    )
    desktop.monkeypatch.setattr(launcher, "run_setup", lambda: wizard)
    started = _install_servers(desktop)
    assert launcher.main([]) == 0
    assert desktop.saved[-1] is wizard
    assert started["agent"].port == 41001


def test_bundled_rootfs_is_imported_once(desktop) -> None:
    """发行版不存在且存在内置 rootfs 时导入一次，并据此保存配置。"""
    desktop.monkeypatch.setattr(
        LauncherConfig, "load", classmethod(lambda cls: None)
    )
    desktop.monkeypatch.setattr(
        launcher, "bundled_rootfs", lambda: Path("/rootfs.tar")
    )
    imported: list[tuple[str, str, str]] = []
    desktop.monkeypatch.setattr(launcher, "distro_exists", lambda name: False)
    desktop.monkeypatch.setattr(
        launcher,
        "import_distro",
        lambda name, install, rootfs: imported.append(
            (name, str(install), str(rootfs))
        ),
    )
    _install_servers(desktop)
    assert launcher.main([]) == 0
    assert imported and imported[0][0] == "CodingAgent"
    assert desktop.saved[-1].distro == "CodingAgent"


def test_existing_bundled_distro_is_not_reimported(desktop) -> None:
    """发行版已存在时跳过导入；若仍调用 import_distro 则测试失败。"""
    desktop.monkeypatch.setattr(
        LauncherConfig, "load", classmethod(lambda cls: None)
    )
    desktop.monkeypatch.setattr(
        launcher, "bundled_rootfs", lambda: Path("/rootfs.tar")
    )
    desktop.monkeypatch.setattr(launcher, "distro_exists", lambda name: True)
    desktop.monkeypatch.setattr(
        launcher,
        "import_distro",
        lambda *args: pytest.fail("不应重复导入"),
    )
    _install_servers(desktop)
    assert launcher.main([]) == 0


def test_rootfs_import_failure_falls_back_to_wizard(desktop) -> None:
    """rootfs 导入失败时回退到配置向导，不直接崩溃。"""
    desktop.monkeypatch.setattr(
        LauncherConfig, "load", classmethod(lambda cls: None)
    )
    desktop.monkeypatch.setattr(
        launcher, "bundled_rootfs", lambda: Path("/rootfs.tar")
    )
    desktop.monkeypatch.setattr(launcher, "distro_exists", lambda name: False)

    def boom(*args):
        """模拟 rootfs 导入失败。"""
        raise OSError("tar broken")

    desktop.monkeypatch.setattr(launcher, "import_distro", boom)
    wizard = LauncherConfig(
        distro="Ubuntu", workspace="/home/u/ws", python="/home/u/py"
    )
    desktop.monkeypatch.setattr(launcher, "run_setup", lambda: wizard)
    _install_servers(desktop)
    assert launcher.main([]) == 0
    assert desktop.saved[-1] is wizard


def test_workspace_and_write_overrides_are_saved(desktop) -> None:
    """--workspace/--write 被应用并写回配置（工作区转成 WSL 路径、允许写为真）。"""
    desktop.monkeypatch.setattr(launcher, "to_wsl_path", lambda p: f"/mnt/{p}")
    _install_servers(desktop)
    assert launcher.main(["--workspace", "D:/ws", "--write"]) == 0
    assert desktop.config.workspace == "/mnt/D:/ws"
    assert desktop.config.allow_write is True
    assert desktop.saved


def test_second_instance_returns_two(desktop) -> None:
    """拿不到单实例锁时返回 2 并且不释放锁（因为未进入持有区间）。"""
    desktop.monkeypatch.setattr(_FakeLock, "acquire", lambda self: False)
    assert launcher.main([]) == 2
    # 拿不到锁时直接返回，没有进入 try/finally，因此不会调用 release。
    assert _FakeLock.instances[-1].released is False


def test_agent_start_failure_returns_three(desktop) -> None:
    """启动 agent 失败时以退出码 3 结束。"""
    desktop.monkeypatch.setattr(
        launcher, "start_agent", lambda *a, **k: (_ for _ in ()).throw(OSError("no"))
    )
    assert launcher.main([]) == 3


def test_open_window_requires_webview(desktop) -> None:
    """缺少 webview（桌面依赖）时打开窗口会抛 RuntimeError 提示。"""
    desktop.monkeypatch.setitem(sys.modules, "webview", None)
    with pytest.raises(RuntimeError, match="desktop"):
        launcher._open_window(None, None, desktop.config)


def test_failure_window_errors_are_swallowed(desktop) -> None:
    """失败提示窗口自身报错被吞掉，不影响最终退出码 3。"""
    desktop.monkeypatch.setattr(
        launcher, "start_agent", lambda *a, **k: (_ for _ in ()).throw(OSError("no"))
    )
    module = _fake_webview()

    def broken_window(*args, **kwargs):
        """模拟窗口创建失败。"""
        raise RuntimeError("no display")

    module.create_window = broken_window
    desktop.monkeypatch.setitem(sys.modules, "webview", module)
    assert launcher.main([]) == 3


def test_control_start_failure_stops_agent_and_returns_three(desktop) -> None:
    """control 启动失败时要先停掉已起的 agent，再以 3 退出（避免留下孤儿进程）。"""
    agent = _Server()
    desktop.monkeypatch.setattr(launcher, "start_agent", lambda *a, **k: agent)
    desktop.monkeypatch.setattr(
        launcher,
        "start_control",
        lambda *a, **k: (_ for _ in ()).throw(OSError("busy")),
    )
    assert launcher.main([]) == 3
    assert agent.stopped is True


def _install_servers(desktop) -> dict[str, _Server]:
    """替换 agent/control 启动与窗口打开，返回可断言的替身集合。"""
    agent = _Server(port=41001)
    control = _Server(port=8781, token="ctl")
    desktop.monkeypatch.setattr(launcher, "start_agent", lambda *a, **k: agent)
    desktop.monkeypatch.setattr(launcher, "start_control", lambda *a, **k: control)
    opened: list[tuple[Any, Any, Any]] = []
    desktop.monkeypatch.setattr(
        launcher, "_open_window", lambda c, a, cfg: opened.append((c, a, cfg))
    )
    return {"agent": agent, "control": control, "opened": opened}  # type: ignore[dict-item]


# ----------------------------------------------------------------------
# setup.py
# ----------------------------------------------------------------------


def _setup_api(monkeypatch, distros=("Ubuntu",), home_dir="/home/me", statuses=None):
    """替换向导探测函数，按 statuses 顺序逐个返回 python 探测结果。"""
    monkeypatch.setattr(setup, "list_distros", lambda: list(distros))
    monkeypatch.setattr(setup, "home", lambda distro: home_dir)
    outcomes = list(statuses or [(True, "deps ok")])
    monkeypatch.setattr(setup, "python_status", lambda distro, py: outcomes.pop(0))
    return setup.SetupApi()


def test_detect_without_distros(monkeypatch) -> None:
    """没有可用发行版时检测结果为 python 不可用，并提示未检测到。"""
    api = _setup_api(monkeypatch, distros=())
    detected = api.detect()
    assert detected["distros"] == []
    assert detected["python_ok"] is False
    assert "未检测到" in detected["python_message"]


def test_detect_picks_first_working_python(monkeypatch) -> None:
    """依次探测 python 候选，命中第一个可用版本即选中 python3 并报告通过。"""
    api = _setup_api(
        monkeypatch,
        statuses=[(False, "missing"), (True, "ok")],
    )
    detected = api.detect()
    assert detected["python_ok"] is True
    assert detected["python"] == "python3"
    assert "依赖检查通过" in detected["python_message"]


def test_detect_reports_last_failure(monkeypatch) -> None:
    """全部候选都失败时，报告最后一条失败原因，供用户排查。"""
    api = _setup_api(
        monkeypatch,
        statuses=[(False, "no venv"), (False, "no python3")],
    )
    detected = api.detect()
    assert detected["python_ok"] is False
    assert "no python3" in detected["python_message"]


def test_detect_wraps_probe_exception(monkeypatch) -> None:
    """探测过程抛异常时不崩溃，转为含「检测失败」与异常类型的提示。"""
    api = _setup_api(monkeypatch)
    monkeypatch.setattr(
        setup, "home", lambda distro: (_ for _ in ()).throw(OSError("wsl down"))
    )
    detected = api.detect()
    assert "检测失败" in detected["python_message"]
    assert "OSError" in detected["python_message"]


def test_pick_folder_without_webview_returns_empty(monkeypatch) -> None:
    """无 webview 时选目录返回空串（而非抛错）。"""
    monkeypatch.setitem(sys.modules, "webview", None)
    assert setup.SetupApi().pick_folder() == ""


def test_pick_folder_converts_selected_path(monkeypatch) -> None:
    """选中的 Windows 路径被转换成 WSL 挂载路径（C:/ws→/mnt/c/ws）。"""
    picked = types.SimpleNamespace(
        windows=[types.SimpleNamespace(create_file_dialog=lambda kind: ["C:/ws"])]
    )
    module = _fake_webview()
    module.windows = picked.windows
    module.FileDialog = types.SimpleNamespace(FOLDER="folder")
    monkeypatch.setitem(sys.modules, "webview", module)
    assert setup.SetupApi().pick_folder() == "/mnt/c/ws"


def test_finish_rejects_invalid_json() -> None:
    """提交的配置不是合法 JSON 时返回统一的「无效的配置」错误。"""
    result = setup.SetupApi().finish("{not json")
    assert result == {"ok": False, "errors": ["无效的配置"]}


def test_finish_returns_validation_errors(monkeypatch) -> None:
    """空 distro、相对 workspace 等校验失败项逐条返回（此处共 3 条）。"""
    api = setup.SetupApi()
    result = api.finish(
        {"distro": "", "workspace": "relative", "python": "python3"}
    )
    assert result["ok"] is False
    assert len(result["errors"]) == 3


def test_finish_checks_python_and_destroys_window(monkeypatch) -> None:
    """配置合法时：确保目录、校验 python 通过、保存结果并销毁向导窗口。"""
    saved: list[tuple[str, str]] = []
    monkeypatch.setattr(setup, "ensure_dir", lambda d, w: saved.append((d, w)))
    monkeypatch.setattr(setup, "python_status", lambda d, p: (True, "ok"))
    module = _fake_webview()
    destroyed: list[bool] = []
    module.windows = [types.SimpleNamespace(destroy=lambda: destroyed.append(True))]
    monkeypatch.setitem(sys.modules, "webview", module)
    api = setup.SetupApi()
    result = api.finish(
        {
            "distro": "Ubuntu",
            "workspace": "/home/me/ws",
            "python": "/home/me/py",
            "allow_write": True,
        }
    )
    assert result == {"ok": True}
    assert api.state.result is not None
    assert api.state.result.allow_write is True
    assert saved == [("Ubuntu", "/home/me/ws")]
    assert destroyed == [True]


def test_finish_tolerates_destroy_failure(monkeypatch) -> None:
    """窗口已关闭导致 destroy 抛错时也要返回成功，不影响保存的配置。"""
    monkeypatch.setattr(setup, "ensure_dir", lambda d, w: None)
    monkeypatch.setattr(setup, "python_status", lambda d, p: (True, "ok"))
    module = _fake_webview()

    def boom() -> None:
        """模拟窗口已被销毁。"""
        raise RuntimeError("window already gone")

    module.windows = [types.SimpleNamespace(destroy=boom)]
    monkeypatch.setitem(sys.modules, "webview", module)
    result = setup.SetupApi().finish(
        {"distro": "Ubuntu", "workspace": "/ws", "python": "/py"}
    )
    assert result == {"ok": True}


def test_finish_reports_unusable_python(monkeypatch) -> None:
    """WSL 内 python 不可用时返回失败，错误信息说明原因。"""
    monkeypatch.setattr(setup, "ensure_dir", lambda d, w: None)
    monkeypatch.setattr(setup, "python_status", lambda d, p: (False, "missing"))
    result = setup.SetupApi().finish(
        {"distro": "Ubuntu", "workspace": "/ws", "python": "/py"}
    )
    assert result["ok"] is False
    assert "WSL Python 不可用" in result["errors"][0]


def test_finish_wraps_probe_exception(monkeypatch) -> None:
    """准备目录阶段抛异常时被包装为错误结果，而不是让向导崩溃。"""
    monkeypatch.setattr(
        setup,
        "ensure_dir",
        lambda d, w: (_ for _ in ()).throw(OSError("cannot mkdir")),
    )
    result = setup.SetupApi().finish(
        {"distro": "Ubuntu", "workspace": "/ws", "python": "/py"}
    )
    assert result["ok"] is False
    assert "OSError" in result["errors"][0]


def test_run_setup_requires_webview(monkeypatch) -> None:
    """运行向导需要 webview 依赖，缺失时抛 RuntimeError。"""
    monkeypatch.setitem(sys.modules, "webview", None)
    with pytest.raises(RuntimeError, match="desktop"):
        setup.run_setup()


def test_run_setup_returns_api_result(monkeypatch) -> None:
    """向导结束后 run_setup 返回 API 生成的配置对象。"""
    module = _fake_webview()
    config = LauncherConfig(
        distro="Ubuntu", workspace="/ws", python="/py", allow_write=False
    )

    def create_window(*args, **kwargs):
        """在创建窗口时把配置塞回 API 结果。"""
        kwargs["js_api"].state.result = config

    module.create_window = create_window
    monkeypatch.setitem(sys.modules, "webview", module)
    assert setup.run_setup() is config


def test_control_accounts_default_on_when_db_configured(monkeypatch) -> None:
    """配了控制面库且未显式关闭时，账号功能默认启用并返回库 URL。"""
    monkeypatch.delenv("AGENT_WEB_ACCOUNTS_ENABLED", raising=False)
    enabled, url = launcher._control_accounts(
        LauncherConfig(
            distro="Ubuntu",
            workspace="/ws",
            python="/py",
            control_db_url="mysql+pymysql://u:p@127.0.0.1/db",
        )
    )
    assert enabled is True
    assert url.startswith("mysql+pymysql")


def test_control_accounts_can_be_disabled_explicitly(monkeypatch) -> None:
    """显式设置 AGENT_WEB_ACCOUNTS_ENABLED=0 时关闭账号，URL 置空。"""
    monkeypatch.setenv("AGENT_WEB_ACCOUNTS_ENABLED", "0")
    enabled, url = launcher._control_accounts(
        LauncherConfig(
            distro="Ubuntu",
            workspace="/ws",
            python="/py",
            control_db_url="mysql+pymysql://u:p@127.0.0.1/db",
        )
    )
    assert enabled is False
    assert url == ""
