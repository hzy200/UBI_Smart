"""CLI 命令模块的晚绑定入口。

测试会 monkeypatch `ubismart.cli.app.console` 与 `.get_settings`。
命令模块若在 import 时直接绑定这两个名字，补丁就只作用在 app 模块上，
命令仍走旧对象。这里用代理把每次访问转发到 app 模块的当前值。
"""

from __future__ import annotations

import sys
from typing import Any


def _app() -> Any:
    """返回当前已加载的 CLI 应用模块。"""
    return sys.modules["ubismart.cli.app"]


class _ConsoleProxy:
    """把属性访问转发到 `cli.app.console` 当前实例的代理。

    测试替换 `cli.app.console` 后，命令模块早年绑定的 `console` 仍能拿到新对象。
    """

    def __getattr__(self, name: str) -> Any:
        """从 CLI 应用的当前 console 实例读取属性。"""
        return getattr(_app().console, name)


console = _ConsoleProxy()


def get_settings() -> Any:
    """按调用时刻转发到 `cli.app.get_settings`，同样为便于测试打补丁。"""
    return _app().get_settings()


def AgentRuntime(*args: Any, **kwargs: Any) -> Any:
    """晚绑定的 AgentRuntime：测试会整体替换 `cli.app.AgentRuntime`。"""
    return _app().AgentRuntime(*args, **kwargs)
