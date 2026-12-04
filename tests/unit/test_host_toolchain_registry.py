"""工具链能力注册：只暴露摘要，不暴露宿主绝对路径。"""

from __future__ import annotations

import json

import pytest

from ubismart.host_broker.toolchain import ToolchainRef, ToolchainRegistry


def test_summary_has_no_absolute_path() -> None:
    """摘要只暴露 id/kind/version 与相对输出根，序列化后不含任何绝对路径。"""
    registry = ToolchainRegistry(
        [
            ToolchainRef(
                id="msvc-14.41",
                kind="cpp",
                version="14.41",
                output_roots=("build", "out/x64"),
            )
        ]
    )
    payload = registry.summary()
    assert payload["toolchains"][0]["id"] == "msvc-14.41"
    assert payload["toolchains"][0]["output_roots"] == ["build", "out/x64"]
    serialized = json.dumps(payload)
    assert "C:\\" not in serialized
    assert "/usr/" not in serialized


def test_register_duplicate_and_invalid_ids() -> None:
    """重复注册同一 id、非法 id（路径穿越/带空格/空串）与非法 kind 都被拒绝。"""
    registry = ToolchainRegistry()
    ref = ToolchainRef(id="python-3.11", kind="python")
    registry.register(ref)
    with pytest.raises(ValueError):
        registry.register(ref)
    for bad in ("../x", "a/b", "", "a b"):
        with pytest.raises(ValueError):
            ToolchainRef(id=bad, kind="python")
    with pytest.raises(ValueError):
        ToolchainRef(id="x", kind="Python!")


def test_output_roots_must_be_relative_and_safe() -> None:
    """输出根必须是安全的相对路径：绝对路径、盘符、越界与空串都拒绝。"""
    for bad in ("/abs", "C:\\build", "../out", "a/../../out", ""):
        with pytest.raises(ValueError):
            ToolchainRef(id="x", kind="cpp", output_roots=(bad,))


def test_get_iter_and_clear() -> None:
    """注册表支持按 id 取、迭代、统计数量，并可清空。"""
    ref = ToolchainRef(id="node-20", kind="node", version="20")
    registry = ToolchainRegistry([ref])
    assert registry.get("node-20") == ref
    assert list(registry) == [ref]
    assert len(registry) == 1
    registry.clear()
    assert len(registry) == 0


def test_commands_resolve_inside_root(tmp_path) -> None:
    """命令只在工具链根目录内解析；解析结果指向真实可执行文件，摘要仍不含根路径。"""
    import os

    root = tmp_path / "tc"
    root.mkdir()
    if os.name == "nt":
        executable = root / "fake.exe"
        executable.write_bytes(b"")
    else:
        executable = root / "fake"
        executable.write_text("#!/bin/sh\n", encoding="utf-8")
        executable.chmod(0o755)
    ref = ToolchainRef(
        id="fake-1",
        kind="shell",
        root=str(root),
        commands=("fake",),
        output_roots=("build",),
    )
    registry = ToolchainRegistry([ref])
    resolved = registry.resolve("fake-1", "fake")
    assert resolved is not None
    assert os.path.samefile(resolved, executable)
    assert registry.exec_roots() == [str(root)]
    serialized = json.dumps(registry.summary())
    assert str(root) not in serialized


def test_unresolvable_command_is_rejected(tmp_path) -> None:
    """声明了根内不存在的命令时，构造注册表就应报错（fail-closed）。"""
    root = tmp_path / "empty"
    root.mkdir()
    with pytest.raises(ValueError):
        ToolchainRegistry(
            [
                ToolchainRef(
                    id="x",
                    kind="shell",
                    root=str(root),
                    commands=("definitely-missing",),
                )
            ]
        )
