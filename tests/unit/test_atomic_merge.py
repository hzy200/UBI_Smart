"""多补丁原子合并：任一失败则整批不落地。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ubismart.orchestrator import merge as merge_module
from ubismart.orchestrator.merge import merge_implement_patches_atomic
from ubismart.sandbox.wsl_exec import ExecResult

pytestmark = pytest.mark.regression


class _FakeSandbox:
    """记录执行过的 git 命令；默认放行，仅让 t2 的补丁应用失败。"""

    def __init__(self) -> None:
        """初始化已执行命令记录。"""
        self.commands: list[str] = []

    def run(
        self, command: str, *, cwd: str | None = None, timeout: int | None = None
    ) -> ExecResult:
        """记录命令；默认放行，仅让 t2 的补丁应用失败。"""
        self.commands.append(command)
        ok = True
        if command.startswith("git apply /") and "patches/t2" in command:
            ok = False
        return ExecResult(
            command=command,
            exit_code=0 if ok else 1,
            stdout="",
            stderr="" if ok else "conflict",
            duration_ms=0,
        )


def _record(task_id: str, patch: str) -> dict[str, Any]:
    """构造一条 implement 成功记录，指向工作区内的补丁路径。"""
    return {
        "task_id": task_id,
        "role": "implement",
        "status": "success",
        "patch_path": f"/ws/.agent/patches/{patch}",
        "files": [f"app/{task_id}.py"],
    }


def test_failure_only_rolls_back_its_component(monkeypatch) -> None:
    """t1/t2 改不同文件时属于不同分量，t2 失败不应拖累 t1。"""
    sandbox = _FakeSandbox()
    rolled_back: list[list[str]] = []

    monkeypatch.setattr(
        merge_module,
        "_patch_paths",
        lambda sandbox, patch, root: (
            [f"app/{patch.rsplit('/', 1)[-1].split('.')[0]}.py"],
            "",
        ),
    )
    monkeypatch.setattr(
        merge_module,
        "_snapshot_paths",
        lambda sandbox, root, paths: ([f"snap-{len(paths)}"], ""),
    )
    monkeypatch.setattr(
        merge_module,
        "_rollback_merged",
        lambda sandbox, root, applied, paths: rolled_back.append(
            [str(item["task_id"]) for item in applied]
        ),
    )

    outcomes = asyncio.run(
        merge_implement_patches_atomic(
            sandbox,  # type: ignore[arg-type]
            "/ws",
            [_record("t1", "t1.patch"), _record("t2", "t2.patch")],
        )
    )

    assert outcomes["t1"][0] is True
    assert outcomes["t2"][0] is False
    assert outcomes["t2"][1]
    # 独立分量没有被回滚。
    assert rolled_back == []


class _FailSecondThreeWay(_FakeSandbox):
    """让 t2 的三方校验（非 cached 阶段）失败，用来触发分量回滚。"""

    def run(
        self, command: str, *, cwd: str | None = None, timeout: int | None = None
    ) -> ExecResult:
        """在基类基础上让 t2 的非 cached 三方校验失败，触发分量回滚。"""
        if (
            command.startswith("git apply --3way ")
            and "--cached" not in command
            and "patches/t2" in command
        ):
            self.commands.append(command)
            return ExecResult(
                command=command,
                exit_code=1,
                stdout="",
                stderr="conflict",
                duration_ms=0,
            )
        return super().run(command, cwd=cwd, timeout=timeout)


def test_failure_rolls_back_the_whole_shared_component(monkeypatch) -> None:
    """t1/t2 命中同一文件时属于同一分量，t2 失败必须回滚 t1。"""
    sandbox = _FailSecondThreeWay()
    rolled_back: list[list[str]] = []

    monkeypatch.setattr(
        merge_module,
        "_patch_paths",
        lambda sandbox, patch, root: (["app/shared.py"], ""),
    )
    monkeypatch.setattr(
        merge_module,
        "_snapshot_paths",
        lambda sandbox, root, paths: (["snap"], ""),
    )
    monkeypatch.setattr(
        merge_module,
        "_rollback_merged",
        lambda sandbox, root, applied, paths: rolled_back.append(
            [str(item["task_id"]) for item in applied]
        ),
    )

    outcomes = asyncio.run(
        merge_implement_patches_atomic(
            sandbox,  # type: ignore[arg-type]
            "/ws",
            [_record("t1", "t1.patch"), _record("t2", "t2.patch")],
            allow_overlap=True,
        )
    )

    assert outcomes["t1"][0] is False
    assert "回滚" in outcomes["t1"][1]
    assert outcomes["t2"][0] is False
    assert rolled_back == [["t1"]]


def test_overlapping_patches_use_three_way_validation(monkeypatch) -> None:
    """允许重叠时依次跑 `--3way --cached`（校验）与 `--3way`（落地），再 reset 索引。"""
    sandbox = _FakeSandbox()
    monkeypatch.setattr(
        merge_module,
        "_patch_paths",
        lambda sandbox, patch, root: (["app/shared.py"], ""),
    )
    monkeypatch.setattr(
        merge_module,
        "_snapshot_paths",
        lambda sandbox, root, paths: (["snap"], ""),
    )

    outcomes = asyncio.run(
        merge_implement_patches_atomic(
            sandbox,  # type: ignore[arg-type]
            "/ws",
            [_record("t1", "t1.patch"), _record("t2", "t2.patch")],
            allow_overlap=True,
        )
    )

    assert outcomes["t1"][0] is True
    assert outcomes["t2"][0] is True
    assert any("--3way --cached" in command for command in sandbox.commands)
    assert any(
        command.startswith("git apply --3way")
        for command in sandbox.commands
    )
    assert "git reset -q" in sandbox.commands


def test_overlapping_patches_are_rejected_without_the_flag(monkeypatch) -> None:
    """未开启 allow_overlap 时检测到文件重叠即拒绝整批，且不执行任何 git apply。"""
    sandbox = _FakeSandbox()
    monkeypatch.setattr(
        merge_module,
        "_patch_paths",
        lambda sandbox, patch, root: (["app/shared.py"], ""),
    )

    outcomes = asyncio.run(
        merge_implement_patches_atomic(
            sandbox,  # type: ignore[arg-type]
            "/ws",
            [_record("t1", "t1.patch"), _record("t2", "t2.patch")],
        )
    )

    assert outcomes["t1"][0] is False
    assert outcomes["t2"][0] is False
    assert "3-way" in outcomes["t1"][1]
    assert not any(
        command.startswith("git apply /") for command in sandbox.commands
    )


def test_all_patches_merge_when_checks_pass(monkeypatch) -> None:
    """全部校验通过时补丁正常应用到工作区，结果为成功。"""
    sandbox = _FakeSandbox()
    monkeypatch.setattr(
        merge_module,
        "_patch_paths",
        lambda sandbox, patch, root: (["app/x.py"], ""),
    )
    monkeypatch.setattr(
        merge_module,
        "_snapshot_paths",
        lambda sandbox, root, paths: (["snap"], ""),
    )
    monkeypatch.setattr(
        merge_module,
        "_rollback_merged",
        lambda *args: None,
    )

    outcomes = asyncio.run(
        merge_implement_patches_atomic(
            sandbox,  # type: ignore[arg-type]
            "/ws",
            [_record("t1", "t1.patch")],
        )
    )

    assert outcomes["t1"][0] is True
    assert any("git apply /ws" in command for command in sandbox.commands)
