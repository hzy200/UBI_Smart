"""更新检查（Phase 5）。

只做“检查 + 打开下载页”，不自动下载/安装：桌面版没有可信签名链时
自动替换 exe 风险过高。清单格式：

    {
      "version": "0.2.0",
      "download_url": "https://example.com/UBISmart-Setup.exe",
      "sha256": "...",
      "notes": "修复 ..."
    }
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from urllib.parse import urlparse

_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")


def manifest_url() -> str:
    """从 `AGENT_UPDATE_MANIFEST_URL` 读取更新清单地址；未配置返回空串。"""
    return os.environ.get("AGENT_UPDATE_MANIFEST_URL", "").strip()


def parse_version(text: str) -> tuple[int, ...]:
    """把 "1.2.3" 这类版本串解析成整数元组。

    允许前导 `v`（如 `v1.2`）；格式不合法时返回空元组，调用方据此判定
    "无法比较"而不是当成 0.0.0。
    """
    value = str(text or "").strip().lstrip("v")
    if not _VERSION_RE.match(value):
        return ()
    return tuple(int(part) for part in value.split("."))


def _newer(latest: str, current: str) -> bool:
    """判断 `latest` 是否比 `current` 新；任一无法解析都返回 False。

    按逐段整数比较，较短版本用 0 补齐（即 1.2 与 1.2.0 等价）。
    """
    left = parse_version(latest)
    right = parse_version(current)
    if not left or not right:
        return False
    width = max(len(left), len(right))
    return left + (0,) * (width - len(left)) > right + (0,) * (
        width - len(right)
    )


def check_update(
    current: str, url: str, *, timeout: float = 5.0
) -> dict:
    """拉取更新清单并与 `current` 比较，返回结构化结果。

    Args:
        current: 当前版本号。
        url: 清单地址，必须是 http(s)。
        timeout: 网络超时（秒）。

    Returns:
        至少含 `ok` / `available` 的 dict。清单不合规或网络失败时
        `ok=False` 并带 `error`，且 `available=False`（fail closed）；
        清单里的下载地址若不是 http(s) 会被清空，避免把用户导向意外 scheme。
    """
    parsed = urlparse(str(url or ""))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return {
            "configured": True,
            "ok": False,
            "available": False,
            "error": "更新清单地址必须是 http(s)",
        }
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "UBISmart-updater"}
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read(256 * 1024).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - 网络/JSON 错误都只是“检查失败”
        return {
            "configured": True,
            "ok": False,
            "available": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(payload, dict):
        return {
            "configured": True,
            "ok": False,
            "available": False,
            "error": "更新清单不是 JSON 对象",
        }
    latest = str(payload.get("version") or "").strip()
    download = str(payload.get("download_url") or "").strip()
    if not parse_version(latest):
        return {
            "configured": True,
            "ok": False,
            "available": False,
            "error": "更新清单缺少合法 version",
        }
    target = urlparse(download)
    if target.scheme not in {"http", "https"} or not target.netloc:
        download = ""
    return {
        "configured": True,
        "ok": True,
        "current": current,
        "latest": latest,
        "available": _newer(latest, current),
        "download_url": download,
        "sha256": str(payload.get("sha256") or ""),
        "notes": str(payload.get("notes") or "")[:4000],
    }
