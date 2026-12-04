"""RFC-0001：工作区 slug、根路径与状态机。"""

from __future__ import annotations

import os

import pytest

from ubismart.control.workspaces import (
    WorkspacePathError,
    WorkspacePolicy,
    WorkspaceStatusError,
    check_transition,
    proposed_slug,
    realpath_within,
    slugify,
    validate_root,
    workspace_root_for,
)


def test_slugify_ascii_and_mixed() -> None:
    """slug 归一化：小写、合并分隔符、非 ASCII 置空。"""
    assert slugify("My Project") == "my-project"
    assert slugify("  A__B..C  ") == "a-b-c"
    assert slugify("项目") == ""
    assert slugify("a" * 100).startswith("a" * 40)


def test_proposed_slug_falls_back_for_non_ascii() -> None:
    """非 ASCII 名回退默认 slug，并限制长度。"""
    slug = proposed_slug("我的项目", "12345678-aaaa-bbbb")
    assert slug == "workspace"
    long_name = "x" * 100
    assert len(proposed_slug(long_name, "12345678")) <= 64


def test_workspace_root_for_builds_tenant_owner_slug() -> None:
    """根路径按 tenant/owner/slug 拼接。"""
    policy = WorkspacePolicy(root="/srv/ws")
    assert (
        workspace_root_for(policy, "tenant", "owner", "Demo")
        == "/srv/ws/tenant/owner/demo"
    )


@pytest.mark.parametrize(
    "tenant,owner,slug",
    [
        ("../etc", "owner", "demo"),
        ("tenant", "a/b", "demo"),
        ("tenant", "owner", "../../etc"),
        ("", "owner", "demo"),
        ("tenant", "..", "demo"),
    ],
)
def test_workspace_root_rejects_bad_segments(
    tenant: str, owner: str, slug: str
) -> None:
    """含越界/空段的分段被拒绝。"""
    policy = WorkspacePolicy(root="/srv/ws")
    with pytest.raises(WorkspacePathError):
        workspace_root_for(policy, tenant, owner, slug)


def test_workspace_root_requires_configured_root() -> None:
    """未配置根目录时拒绝。"""
    with pytest.raises(WorkspacePathError):
        workspace_root_for(WorkspacePolicy(), "t", "o", "demo")


def test_validate_root_accepts_hosted_path_inside_root() -> None:
    """root 内的托管路径判定 ext4、非降级。"""
    policy = WorkspacePolicy(root="/srv/ws")
    root, kind, degraded = validate_root(
        policy, "/srv/ws/t/o/demo", source="upload"
    )
    assert root == "/srv/ws/t/o/demo"
    assert kind == "ext4"
    assert degraded is False


def test_validate_root_rejects_escape() -> None:
    """含 .. 逃逸的路径被拒绝。"""
    policy = WorkspacePolicy(root="/srv/ws")
    with pytest.raises(WorkspacePathError):
        validate_root(policy, "/srv/ws/../etc", source="upload")


def test_validate_root_rejects_windows_path_for_hosted_source() -> None:
    """托管来源拒绝 Windows 路径。"""
    policy = WorkspacePolicy(root="/srv/ws")
    with pytest.raises(WorkspacePathError):
        validate_root(policy, r"D:\proj", source="local_import")


def test_validate_root_rejects_mount_without_allowlist() -> None:
    """未配置挂载白名单时拒绝挂载路径。"""
    policy = WorkspacePolicy(root="/srv/ws")
    with pytest.raises(WorkspacePathError):
        validate_root(policy, "/mnt/d/proj", source="local_mount")


def test_validate_root_rejects_mount_outside_allowlist() -> None:
    """挂载路径不在白名单内被拒绝。"""
    policy = WorkspacePolicy(root="/srv/ws", mount_roots=("/mnt/d",))
    with pytest.raises(WorkspacePathError):
        validate_root(policy, "/mnt/e/proj", source="local_mount")


def test_validate_root_accepts_mount_inside_allowlist() -> None:
    """白名单内挂载路径被接受并标记降级。"""
    policy = WorkspacePolicy(root="/srv/ws", mount_roots=("/mnt/d",))
    root, kind, degraded = validate_root(
        policy, r"D:\proj", source="local_mount"
    )
    assert root == "/mnt/d/proj"
    assert kind == "mount"
    assert degraded is True


def test_validate_root_rejects_unknown_source() -> None:
    """未知来源类型被拒绝。"""
    policy = WorkspacePolicy(root="/srv/ws")
    with pytest.raises(WorkspacePathError):
        validate_root(policy, "/srv/ws/t/o/x", source="ftp")


def test_realpath_within_is_a_noop_on_windows() -> None:
    """Windows 上 realpath 检查为 no-op。"""
    if os.name != "nt":
        pytest.skip("Windows-specific behavior")
    assert realpath_within("/srv/ws/t/o/x", "/srv/ws") == "/srv/ws/t/o/x"


def test_state_machine_accepts_known_transitions() -> None:
    """工作区状态机接受已定义转移。"""
    assert check_transition("provisioning", "active") == "active"
    assert check_transition("active", "archived") == "archived"
    assert check_transition("archived", "active") == "active"
    assert check_transition("active", "deleted") == "deleted"
    assert check_transition("failed", "deleted") == "deleted"


@pytest.mark.parametrize(
    "current,target",
    [
        ("active", "provisioning"),
        ("failed", "active"),
        ("deleted", "active"),
        ("unknown", "active"),
        ("active", "unknown"),
    ],
)
def test_state_machine_rejects_illegal_transitions(
    current: str, target: str
) -> None:
    """非法状态转移抛 WorkspaceStatusError。"""
    with pytest.raises(WorkspaceStatusError):
        check_transition(current, target)
