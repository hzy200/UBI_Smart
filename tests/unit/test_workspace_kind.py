"""host 工作区只存 handle，不在 A2 保存绝对路径。"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine

from ubismart.control.schema import Base
from ubismart.control.workspaces import (
    WorkspacePathError,
    WorkspacePolicy,
    WorkspaceStore,
)


def _store(tmp_path) -> WorkspaceStore:
    """构造使用临时 SQLite 与固定工作区策略的 WorkspaceStore。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'control.db'}", future=True)
    Base.metadata.create_all(engine)
    return WorkspaceStore(
        engine,
        WorkspacePolicy(root="/srv/ws", archive_root="/srv/archive"),
    )


def test_host_workspace_stores_handle_not_path(tmp_path) -> None:
    """host 工作区只在 A2 存不透明 handle，绝对路径留在本地且为空。

    `root_path` 必须为空、`root_kind` 记为 ntfs，确保服务端数据库里
    不泄露客户端真实路径（见 ADR-0015 的 root_handle 约束）。
    """
    store = _store(tmp_path)
    created = store.create(
        "tenant",
        "alice",
        "Host Project",
        source="local_mount",
        kind="host",
        a2l_id="a2l-1",
        root_handle="h_abc",
        status="active",
    )
    assert created["kind"] == "host"
    assert created["a2l_id"] == "a2l-1"
    assert created["root_handle"] == "h_abc"
    assert created["root_path"] == ""
    assert created["root_kind"] == "ntfs"
    assert store.get(created["workspace_id"])["kind"] == "host"


def test_host_workspace_requires_handle_and_rejects_path(tmp_path) -> None:
    """host 工作区缺 handle 或同时给了绝对路径都必须报错，绝不静默降级。"""
    store = _store(tmp_path)
    with pytest.raises(WorkspacePathError):
        store.create(
            "tenant", "alice", "Host", source="local_mount", kind="host"
        )
    with pytest.raises(WorkspacePathError):
        store.create(
            "tenant",
            "alice",
            "Host",
            source="local_mount",
            kind="host",
            root_handle="h_1",
            root_path="/tmp/x",
        )


def test_sandbox_default_unchanged(tmp_path) -> None:
    """不传 kind 时仍默认 sandbox：分配 root_path、handle 为空，保持旧行为。"""
    store = _store(tmp_path)
    created = store.create("tenant", "alice", "Sandbox")
    assert created["kind"] == "sandbox"
    assert created["root_path"].startswith("/srv/ws/")
    assert created["root_handle"] == ""
