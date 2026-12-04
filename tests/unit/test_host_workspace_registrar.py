"""A2L 本机工作区注册：路径只留在客户端，返回 handle。"""

from __future__ import annotations

import asyncio

import pytest

from ubismart.host_broker.errors import BrokerOpError
from ubismart.host_broker.protocol import CANCELLED
from ubismart.host_broker.store import WorkspaceRootStore
from ubismart.host_broker.workspace_registry import TkWorkspaceRegistrar


def test_register_returns_handle_and_stores_root(tmp_path) -> None:
    """注册返回 workspace_id/root_handle 并落本地映射；重复注册结果稳定。

    绝对路径只存在客户端 `roots` 里，A2 侧只拿到不透明 handle。
    """
    project = tmp_path / "project"
    project.mkdir()
    roots: dict[str, str] = {}
    registrar = TkWorkspaceRegistrar(
        roots, a2l_id="a2l-1", picker=lambda: str(project)
    )
    data = asyncio.run(registrar.register())
    assert data["workspace_id"].startswith("ws_")
    assert data["root_handle"].startswith("h_")
    assert data["a2l_id"] == "a2l-1"
    assert roots[data["workspace_id"]] == str(project)

    again = asyncio.run(registrar.register())
    assert again["workspace_id"] == data["workspace_id"]
    assert again["root_handle"] == data["root_handle"]


def test_registered_root_survives_a2l_restart(tmp_path) -> None:
    """注册写入本地持久化映射，A2L 重启后无需重新选目录即可恢复。"""
    project = tmp_path / "project"
    project.mkdir()
    store = WorkspaceRootStore(tmp_path / "map.db")
    roots: dict[str, str] = {}
    data = asyncio.run(
        TkWorkspaceRegistrar(
            roots,
            a2l_id="a2l-1",
            picker=lambda: str(project),
            store=store,
        ).register()
    )

    # 新进程从本地映射恢复；A2 不需要重新选目录。
    restarted = store.load()
    assert restarted == {data["workspace_id"]: str(project)}


def test_store_upsert_is_idempotent(tmp_path) -> None:
    """同一 workspace_id 重复 upsert 不产生重复行，remove 后映射为空。"""
    store = WorkspaceRootStore(tmp_path / "map.db")
    store.upsert(
        "ws-1",
        r"C:\proj",
        display_name="proj",
        root_handle="h-1",
        a2l_id="a2l-1",
    )
    store.upsert(
        "ws-1",
        r"C:\proj",
        display_name="proj",
        root_handle="h-1",
        a2l_id="a2l-1",
    )
    assert store.load() == {"ws-1": r"C:\proj"}
    store.remove("ws-1")
    assert store.load() == {}


def test_register_cancel_is_explicit(tmp_path) -> None:
    """用户取消选择（空路径）应抛出 CANCELLED 代码的 BrokerOpError。"""
    registrar = TkWorkspaceRegistrar(
        {}, a2l_id="a2l-1", picker=lambda: ""
    )
    with pytest.raises(BrokerOpError) as exc:
        asyncio.run(registrar.register())
    assert exc.value.code == CANCELLED


def test_register_rejects_non_directory(tmp_path) -> None:
    """选择了普通文件而非目录时，注册必须拒绝（host 工作区根只能是目录）。"""
    file_path = tmp_path / "a.txt"
    file_path.write_text("x", encoding="utf-8")
    registrar = TkWorkspaceRegistrar(
        {}, a2l_id="a2l-1", picker=lambda: str(file_path)
    )
    with pytest.raises(BrokerOpError):
        asyncio.run(registrar.register())
