"""宿主侧内部执行白名单（ADR-0011）。

这些调用绕过工具层与命令分级，所以必须显式标记 origin/kind，并且命令前缀
要与 kind 匹配。测试同时锁定：orchestrator 包内不再出现直接的 sandbox.run。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from ubismart.execution.host_ops import (
    HOST_KINDS,
    HOST_ORIGIN,
    HostExecutionDenied,
    host_run,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "ubismart"


class _FakeSandbox:
    """记录式假沙箱：记录 (命令, cwd) 并返回成功。"""

    def __init__(self) -> None:
        """初始化 (命令, cwd) 调用记录。"""
        self.calls: list[tuple[str, str | None]] = []

    def run(self, command: str, *, cwd: str | None = None) -> Any:
        """记录调用并返回 ok。"""
        self.calls.append((command, cwd))
        return "ok"


_SAMPLES = {
    "git_apply": "git apply --check /ws/.agent/patches/t.patch",
    "git_read_tree": "GIT_INDEX_FILE='/tmp/idx' git read-tree HEAD",
    "git_reset": "git reset -q",
    "git_worktree": "git worktree prune",
    "git_patch_prepare": "git diff --cached --binary HEAD -- .",
    "git_probe": "inside=$(git rev-parse --is-inside-work-tree 2>/dev/null)",
    "git_seed_probe": "git diff --binary HEAD -- .",
    "git_seed_baseline": "git write-tree",
    "git_seed_commit": (
        "set -e\nmkdir -p .agent\nidx=.agent/seed-index-deadbeef"
    ),
    "worktree_prepare": "mkdir -p /ws/.agent/worktrees",
    "worktree_cleanup": "rm -rf /ws/.agent/worktrees/t1",
    "merge_temp_cleanup": "rm -f /tmp/agent-merge-index-deadbeef",
    "snapshot_read": "python3 - <<'__AGENT_SNAPSHOT__'",
    "repo_survey": 'echo "AGENT_DIRS"',
    "workspace_import_prepare": "mkdir -p /home/agent/ws/demo.import-abc",
    "workspace_import": (
        "tar -C '/mnt/d/proj' --exclude=./.agent -cf - . "
        "| tar -C '/home/agent/ws/demo.import-abc' -xf -"
    ),
    "workspace_import_cleanup": "rm -rf /home/agent/ws/demo.import-abc",
    "workspace_git_init": "git init -q",
    "workspace_revision_add": "git add -A",
    "workspace_revision_commit": "git commit -q -m upload --allow-empty",
    "workspace_revision_probe": "git rev-parse HEAD",
    "workspace_rollback": "git reset --hard abc123",
    "workspace_archive_delete": "rm -f /srv/archive/rev.tar.gz",
}


def test_every_whitelisted_kind_has_a_sample() -> None:
    """白名单新增 kind 时必须补一条可执行样例，防止“登记了但没人知道怎么用”。"""
    assert set(_SAMPLES) == set(HOST_KINDS)


@pytest.mark.parametrize("kind", sorted(_SAMPLES))
def test_whitelisted_kind_runs_the_command(kind: str) -> None:
    """每个白名单 kind 对应的样例命令都被放行，且原样透传给沙箱。"""
    sandbox = _FakeSandbox()
    command = _SAMPLES[kind]
    assert (
        host_run(
            sandbox,
            command,
            origin=HOST_ORIGIN,
            kind=kind,
            cwd="/ws",
        )
        == "ok"
    )
    assert sandbox.calls == [(command, "/ws")]


def test_unknown_origin_is_rejected() -> None:
    """origin 不是宿主内部来源时直接拒绝，且不触达沙箱。"""
    sandbox = _FakeSandbox()
    with pytest.raises(HostExecutionDenied, match="origin"):
        host_run(
            sandbox,
            "git apply /ws/t.patch",
            origin="agent",
            kind="git_apply",
            cwd="/ws",
        )
    assert sandbox.calls == []


def test_unknown_kind_is_rejected() -> None:
    """未登记的 kind 一律拒绝，禁止绕过白名单执行。"""
    sandbox = _FakeSandbox()
    with pytest.raises(HostExecutionDenied, match="kind"):
        host_run(
            sandbox,
            "git apply /ws/t.patch",
            origin=HOST_ORIGIN,
            kind="anything",
            cwd="/ws",
        )
    assert sandbox.calls == []


def test_kind_must_match_the_command() -> None:
    """命令前缀必须与声明的 kind 匹配，否则拒绝（防止借壳执行）。"""
    sandbox = _FakeSandbox()
    with pytest.raises(HostExecutionDenied, match="不允许命令"):
        host_run(
            sandbox,
            "rm -rf /ws",
            origin=HOST_ORIGIN,
            kind="git_apply",
            cwd="/ws",
        )
    assert sandbox.calls == []


def test_env_assignment_prefix_is_ignored_for_matching() -> None:
    """3-way 预演通过 `GIT_INDEX_FILE=...` 前缀设置临时 index，不能因此被拒。"""
    sandbox = _FakeSandbox()
    host_run(
        sandbox,
        "GIT_INDEX_FILE='/tmp/idx with space' git read-tree HEAD",
        origin=HOST_ORIGIN,
        kind="git_read_tree",
        cwd="/ws",
    )
    assert len(sandbox.calls) == 1


def _direct_sandbox_run_calls(path: Path) -> list[int]:
    """静态扫描文件里 `sandbox.run(...)` 调用的行号。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "run"
            and isinstance(func.value, ast.Name)
            and func.value.id == "sandbox"
        ):
            lines.append(node.lineno)
    return lines


def test_orchestrator_has_no_unmarked_sandbox_execution() -> None:
    """orchestrator 里所有宿主执行都必须经 host_run（ADR-0011 白名单）。"""
    offenders: list[str] = []
    for path in sorted((SRC / "orchestrator").rglob("*.py")):
        lines = _direct_sandbox_run_calls(path)
        if lines:
            offenders.append(f"{path.relative_to(SRC)}:{lines}")
    assert not offenders, (
        "发现绕过 host_run 的宿主执行：" + "；".join(offenders)
    )


# ---------------- A4 之外的裸 sandbox.run ----------------

_A4_PACKAGES = ("execution", "tools", "sandbox")

# `sandbox.run` 直接透传命令：没有 `classify()` 分级、没有审批闸门、也常常
# 不在工具边界的审计里。A4 之外每个还在这么干的位置都是一条"第二条执行路径"。
#
# 曾冻结 7 个模块（memory / instructions / tenancy / python_index /
# agents.policy / cli.app / cli.platform），2026-10-29 全部迁到 A4 能力上：
# 探活改成固定意图（`sandbox/probe.py`），其余改用 `SandboxFs`。
# 基线现在必须是**空的** —— 新增任何一处都直接失败（见 TD-034）。
_FROZEN_DIRECT_RUN_MODULES: set[str] = set()


def _module_of(path: Path) -> str:
    """把源码文件路径换算成 ubismart.* 模块名。"""
    return ".".join(
        ["ubismart", *path.relative_to(SRC).with_suffix("").parts]
    )


def _sandbox_run_lines(path: Path) -> list[int]:
    """找出 `<名字里带 sandbox 的对象>.run(...)` 的调用行。

    按名字判断而不是按类型 —— 静态扫描拿不到类型。所以这条测试是"不许新增"
    的棘轮，不是万能检测：真正堵住第二条执行路径要靠每次偿还后把它们从冻结
    清单里删掉。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "run":
            continue
        receiver = func.value
        name = ""
        if isinstance(receiver, ast.Name):
            name = receiver.id
        elif isinstance(receiver, ast.Attribute):
            name = receiver.attr
        if "sandbox" in name.lower():
            lines.append(node.lineno)
    return lines


def _scan_direct_runs() -> dict[str, list[int]]:
    """扫描 A4 包之外所有模块里的裸 sandbox.run，返回 模块名 → 行号。"""
    found: dict[str, list[int]] = {}
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        parts = path.relative_to(SRC).parts
        if parts and parts[0] in _A4_PACKAGES:
            continue
        lines = _sandbox_run_lines(path)
        if lines:
            found[_module_of(path)] = lines
    return found


def test_sandbox_run_outside_a4_is_frozen() -> None:
    """A4 之外不得新增裸 sandbox.run；冻结清单也必须为空（债务已还清）。"""
    found = _scan_direct_runs()
    assert not set(found) - _FROZEN_DIRECT_RUN_MODULES, (
        "A4 之外出现了新的裸 sandbox.run（绕过分级/审批/审计）："
        + "；".join(
            f"{name}:{lines}"
            for name, lines in sorted(found.items())
            if name not in _FROZEN_DIRECT_RUN_MODULES
        )
    )
    assert not _FROZEN_DIRECT_RUN_MODULES - set(found), (
        f"冻结清单里的模块已不再裸跑 sandbox.run："
        f"{sorted(_FROZEN_DIRECT_RUN_MODULES - set(found))}。"
        f"请从这里删掉 —— 基线不留已经还完的债。"
    )
