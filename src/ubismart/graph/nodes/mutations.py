"""工作区改动追踪：判定一次调用是否改动了工作区，并把证据累加进图状态。

从 `graph/nodes/tools.py` 拆出，只做职责归类；方法体未改动。这里判断的是
“要不要跑验证 / 要不要让模型重读”，不是审批或安全边界 —— 那些仍在
`approve.py` 与 `tools.py` 的执行咽喉里。
"""

from __future__ import annotations

from typing import Any

from ubismart.graph.nodes.approve import tool_level
from ubismart.sandbox.policy import CommandLevel
from ubismart.tools.deps import DEPS_INSTALL
from ubismart.tools.files import (
    COPY_TOOL_NAME,
    DELETE_TOOL_NAME,
    EDIT_MANY_TOOL_NAME,
    EDIT_TOOL_NAME,
    MKDIR_TOOL_NAME,
    MOVE_TOOL_NAME,
    RESTORE_TOOL_NAME,
    WRITE_TOOL_NAME,
)
from ubismart.tools.git import GIT_ADD, GIT_COMMIT
from ubismart.tools.host_exec import HOST_EXEC_TOOL_NAME
from ubismart.tools.shell import SHELL_TOOL_NAME
from ubismart.tools.testrun import RUN_TESTS_TOOL

# 成功的这些调用会改变工作区，本步因此需要跑一次验证
MUTATING_TOOLS = frozenset(
    {
        WRITE_TOOL_NAME,
        EDIT_TOOL_NAME,
        EDIT_MANY_TOOL_NAME,
        RESTORE_TOOL_NAME,
        MOVE_TOOL_NAME,
        COPY_TOOL_NAME,
        DELETE_TOOL_NAME,
        MKDIR_TOOL_NAME,
        GIT_ADD,
        GIT_COMMIT,
        DEPS_INSTALL,
    }
)

# 只有这些文件工具会改变文件内容，需要把路径记进 stale_paths。
# list/mkdir 不改变已有文件的读取结果，不需要让模型重读。
STALE_TOOLS = frozenset(
    {
        WRITE_TOOL_NAME,
        EDIT_TOOL_NAME,
        EDIT_MANY_TOOL_NAME,
        RESTORE_TOOL_NAME,
        MOVE_TOOL_NAME,
        COPY_TOOL_NAME,
        DELETE_TOOL_NAME,
    }
)

# 经 shell 的改动不会生成快照/FileChanged —— 提示模型改用受控的文件工具
SHELL_MUTATION_NOTE = (
    "\n提示：这条命令改动了工作区，但**没有快照留底**，无法用 file_restore 回滚。"
    "后续改动请改用 file_write / file_edit，才能被记录并可回滚。"
)


def parse_git_status_porcelain(text: str) -> list[str]:
    """从 `git status --porcelain` 提取路径；重命名取新路径。

    只用于“这条 shell 是否改了工作区”的观测，不做安全判定。`.agent/` 与
    `__pycache__/` 是 agent 自身的产物，不算用户改动。
    """
    paths: list[str] = []
    for line in str(text or "").splitlines():
        if len(line) < 4:
            continue
        raw = line[3:].strip()
        if not raw:
            continue
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1].strip()
        path = raw.strip('"')
        if not path:
            continue
        normalized = path.replace("\\", "/")
        if normalized.startswith(".agent/") or "/__pycache__/" in normalized:
            continue
        if normalized.endswith(".pyc"):
            continue
        if path not in paths:
            paths.append(path)
    return paths


def needs_journal(name: str, args: dict[str, Any]) -> bool:
    """这次调用是否可能产生不可逆副作用。

    只读工具不需要日志；写文件、git、依赖安装、测试执行（会跑工作区代码）
    以及写入类 shell 命令需要，避免崩溃恢复时重复执行。
    """
    if name in {RUN_TESTS_TOOL, HOST_EXEC_TOOL_NAME}:
        return True
    if name in MUTATING_TOOLS:
        return True
    if name == SHELL_TOOL_NAME:
        return tool_level(name, args) >= CommandLevel.LOW_WRITE
    return False


def mutates_workspace(name: str, args: dict[str, Any]) -> bool:
    """这次调用是否改动了工作区 —— 决定本步要不要跑验证。

    只认工具名会漏掉经 shell 的修改（`sed -i` / `git add` / `mkdir`…）：
    那些调用同样改了文件，却不会置 `dirty`，verify 就被跳过了。
    """
    if name in {HOST_EXEC_TOOL_NAME, *MUTATING_TOOLS}:
        return True
    if name == SHELL_TOOL_NAME:
        return tool_level(name, args) >= CommandLevel.LOW_WRITE
    return False


def record_stale(
    name: str,
    args: dict[str, Any],
    artifact: dict[str, Any],
    stale_paths: list[str],
) -> list[str]:
    """把本次改动涉及的文件记进 stale_paths（只留最近 50 个）。"""
    artifact_files = artifact.get("files")
    if isinstance(artifact_files, list) and artifact_files:
        changed_paths = [str(item) for item in artifact_files]
    else:
        changed_paths = [str(artifact.get("path") or args.get("path") or "")]
    if name in {MOVE_TOOL_NAME, COPY_TOOL_NAME}:
        changed_paths.append(str(args.get("source") or ""))
    for changed in changed_paths:
        if changed and changed not in stale_paths:
            stale_paths.append(changed)
            del stale_paths[:-50]
    return stale_paths


def track_mutation(
    name: str,
    args: dict[str, Any],
    artifact: dict[str, Any],
    content: str,
    dirty: bool,
    run_dirty: bool,
    file_dirty: bool,
    stale_paths: list[str],
) -> tuple[bool, bool, bool, list[str], str]:
    """根据一次工具调用的产物更新 dirty / run_dirty / file_dirty 与 stale_paths。

    返回 `(dirty, run_dirty, file_dirty, stale_paths, content)`。文件工具只有在
    产物 `ok`/`partial` 时才置位；shell 无论退出码都置位（改动可能已发生）。
    只有文件内容工具会置 `file_dirty` 并登记路径；shell 仍置 `run_dirty`，
    让验证照跑，但不把它当作“源码已改”的证据。shell 命中时给 content 追加
    无快照提示。
    """
    # "改动了工作区"与"这次调用成功了"是两件事，不能互相否决。
    # shell 尤其如此：sed -i 改完了才失败、gcc 出了产物才报错，
    # 非零退出不代表没动过文件 —— 那种情况下跳过验证最危险。
    # 文件工具则相反：ok=False 就是没写成（路径越界、替换没命中…），
    # 它的 ok 正好是"改动是否发生"，所以只有它才看 ok。
    if (
        name == SHELL_TOOL_NAME
        or artifact.get("ok")
        or artifact.get("partial")
    ):
        dirty = True
        run_dirty = True
        if name in STALE_TOOLS:
            # 只有文件内容工具才置 file_dirty。shell 可能只改了缓存/测试产物，
            # 不能拿它当“源码已改”的证据；但它仍置 run_dirty，验证照跑。
            file_dirty = True
            stale_paths = record_stale(
                name, args, artifact, stale_paths
            )
    if name == SHELL_TOOL_NAME:
        content += SHELL_MUTATION_NOTE
    return dirty, run_dirty, file_dirty, stale_paths, content
