"""桌面 GUI：pywebview 窗口 + 本地 FastAPI 服务。

与 Web 共用同一套后端与前端；桌面模式只监听 loopback，并使用每次启动
生成的随机 token，避免本机其他进程直接调用 API。

本包只是启动壳：真正的执行仍由 supervisor 拉起的 A2（控制面）/A3（Agent
Server）/A2L（宿主能力代理）进程完成，窗口关闭时它们随之停止；这里不实现
任何业务逻辑。桌面入口分两种模式：`bootstrap`（同进程 Web 服务 + 窗口）与
`launcher`（配置向导 + 双进程 supervisor + 看门狗）。
"""

from ubismart.desktop.bootstrap import DesktopServer, run_desktop

__all__ = ["DesktopServer", "run_desktop"]
