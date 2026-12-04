"""版本命令。"""

from __future__ import annotations

import importlib.metadata as metadata

import typer

from ubismart.cli.context import console


def _package_version() -> str:
    """读取已安装包版本；两个发行名都找不到时返回 "unknown"。"""
    for dist in ("ubismart", "coding-agent"):
        try:
            return metadata.version(dist)
        except metadata.PackageNotFoundError:
            continue
    return "unknown"

def _version_callback(value: bool) -> None:
    """`--version` 的 eager 回调：值为真时打印版本并立即退出。"""
    if value:
        console.print(_package_version())
        raise typer.Exit()

def version() -> None:
    """显示当前安装的版本。"""
    console.print(_package_version())
