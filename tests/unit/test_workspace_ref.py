"""WorkspaceRef：跨层只传句柄，不传宿主绝对路径。"""

from __future__ import annotations

import pytest

from ubismart.workspace.model import (
    WorkspaceRef,
    normalize_workspace_kind,
)


def test_host_ref_requires_opaque_handle() -> None:
    """host 工作区只持有不透明句柄，不暴露真实路径。"""
    ref = WorkspaceRef(
        workspace_id="ws_1",
        kind="host",
        root_handle="h_abc-123",
        display_name="demo",
    )
    assert ref.kind == "host"
    assert ref.root_handle == "h_abc-123"


def test_host_ref_rejects_missing_handle() -> None:
    """host 工作区缺少 root_handle 时构造即失败，避免退化成路径。"""
    with pytest.raises(ValueError):
        WorkspaceRef(workspace_id="ws_1", kind="host")


def test_handle_rejects_path_characters() -> None:
    """句柄里出现路径分隔符或盘符说明泄露了真实路径，应被拒绝。"""
    for handle in ("C:\\work", "/home/a", "a/b", "a:b"):
        with pytest.raises(ValueError):
            WorkspaceRef(workspace_id="ws_1", kind="host", root_handle=handle)


def test_unknown_kind_falls_back_to_sandbox() -> None:
    """未知 kind 安全回退到 sandbox；大小写与空串也按规范归一。"""
    ref = WorkspaceRef(workspace_id="ws_1", kind="weird")  # type: ignore[arg-type]
    assert ref.kind == "sandbox"
    assert normalize_workspace_kind("HOST") == "host"
    assert normalize_workspace_kind("") == "sandbox"


def test_roundtrip_keeps_handle_not_path() -> None:
    """序列化往返只带句柄字段，不含任何绝对路径字段。"""
    ref = WorkspaceRef("ws_1", "host", "h_1", "Demo")
    payload = ref.to_dict()
    assert payload["root_handle"] == "h_1"
    assert "root_path" not in payload
    assert WorkspaceRef.from_dict(payload) == ref
