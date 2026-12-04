"""桌面进程使用的 loopback HTTP 助手。

独立于旧 `bootstrap`（同进程宿主模式），supervisor 只依赖这里。
"""

from __future__ import annotations

import time
import urllib.request


def local_open(request, timeout: float):
    """本地 loopback 请求显式绕过环境 HTTP(S)_PROXY。

    Args:
        request: 已构造好的 `urllib.request.Request`。
        timeout: 单次请求超时（秒）。

    Returns:
        opener 返回的响应对象，调用方负责关闭与读取。

    Why:
        系统 `HTTP(S)_PROXY` 环境变量会把 127.0.0.1 也导向代理，这里显式
        传入空 `ProxyHandler({})`，保证请求只连本机。
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(request, timeout=timeout)


def wait_health(url: str, timeout_s: float = 30.0) -> None:
    """WSL→Windows 的 loopback 转发在冷启动时可能慢几秒，给足重试时间。

    Args:
        url: 健康检查地址（通常是 `/healthz`）。
        timeout_s: 总等待时间（秒），内部每 0.2s 重试一次。

    Raises:
        RuntimeError: 在 `timeout_s` 内始终未返回 200。
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with local_open(url, 1.0) as response:
                if response.status == 200:
                    return
        except Exception:  # noqa: BLE001 - 启动阶段重试
            time.sleep(0.2)
    raise RuntimeError("桌面本地服务健康检查失败")
