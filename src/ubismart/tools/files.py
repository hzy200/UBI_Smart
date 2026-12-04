"""文件工具：模型修改代码的唯一通道。

设计要点（对应「Shell 与文件工具分离的双工具架构」）：

- **不走 shell**：内容经 base64 在沙箱内落盘，不经过命令行解释，不受引号/换行影响。
- **精确替换**：`file_edit` 要求 `old_string` 在文件中唯一，出现 0 次或多于 1 次都拒绝执行，
  并把原因回灌给模型让它补充上下文 —— 这是「修改精确」的实现方式。
- **写前备份**：覆盖或编辑前把原文件存进 `.agent/backups/<snapshot_id>/`，
  回滚时据此还原（见 `sandbox/snapshots.py`）。
- **路径双重校验**：词法 + realpath（见 sandbox/fs.py），堵住符号链接逃逸。
"""

from __future__ import annotations

import ast
from collections.abc import MutableMapping
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool

from ubismart.config import Settings
from ubismart.execution.file_access import FileAccess, SandboxFileAccess
from ubismart.platform.observability import note_silent_failure
from ubismart.protocol.diffing import count_changes, unified_diff
from ubismart.sandbox.fs import SandboxFs, SandboxFsError, SandboxFsTooLarge
from ubismart.sandbox.pathguard import SandboxPathError
from ubismart.sandbox.snapshots import MAX_OPERATIONAL_BYTES, SnapshotStore
from ubismart.sandbox.wsl_exec import WslSandbox, resolve_workspace
from ubismart.security.read_policy import protected_read_reason
from ubismart.security.secrets import redact_secrets
from ubismart.security.write_policy import protected_write_reason
from ubismart.tools.artifacts import CallArtifact, FileArtifact, pack
from ubismart.tools.file_models import (
    DEFAULT_READ_LINES,
    CopyInput,
    DeleteInput,
    EditInput,
    EditManyInput,
    ListDirInput,
    MkdirInput,
    MoveInput,
    ReadInput,
    RestoreInput,
    WriteInput,
)
from ubismart.tools.file_support import (
    _changed_since_read as _changed_since_read,
)
from ubismart.tools.file_support import _relpath

READ_TOOL_NAME = "file_read"
WRITE_TOOL_NAME = "file_write"
EDIT_TOOL_NAME = "file_edit"
RESTORE_TOOL_NAME = "file_restore"
MOVE_TOOL_NAME = "file_move"
COPY_TOOL_NAME = "file_copy"
DELETE_TOOL_NAME = "file_delete"
MKDIR_TOOL_NAME = "file_mkdir"
LIST_TOOL_NAME = "file_list"
EDIT_MANY_TOOL_NAME = "file_edit_many"

_STALE_READ_MESSAGE = (
    "文件在最后一次读取之后被其他进程修改过，已拒绝覆盖（避免丢掉别人的改动）。"
    "请先用 file_read 重新读取，再基于最新内容提交修改。"
)


READ_DESCRIPTION = """\
读取工作区内某个文本文件的内容，返回带行号的文本。

何时使用：需要查看代码、配置、日志的具体内容时。
注意：只读，不会修改文件。大文件请用 offset/limit 分段读取。
"""

WRITE_DESCRIPTION = """\
把完整内容写入工作区内的文件（存在则覆盖，不存在则创建）。

何时使用：新建文件，或需要整体重写一个小文件。
何时不用：只想改几行时请用 file_edit —— 覆盖式写入容易丢掉别处的改动。
"""

EDIT_DESCRIPTION = """\
在工作区内的文件里做一次精确的字符串替换。

要求 old_string 在文件中**唯一出现**：
- 出现 0 次 → 拒绝，请先读取文件确认实际内容。
- 出现多次 → 拒绝，请把 old_string 扩展到包含上下文的唯一片段（或显式用 replace_all）。
这条约束是为了保证修改精确、可预测。

何时使用：改动已有文件的局部内容。
"""

RESTORE_DESCRIPTION = """\
把一个文件回滚到之前某次修改前的状态。

何时使用：你刚做的修改是错的、或用户要求撤销时。
不传参数则回滚最近一次文件改动；也可以给 path 回滚该文件最近一次修改，
或用 snapshot_id 指定具体快照。

回滚前会先给当前内容留底，所以这次回滚本身也可以再回滚。
注意：回滚一次**新建**（file_write 建出来的文件）会**删掉**那个文件 ——
留底时它并不存在，还原成空文件只是留下一堆删不掉的垃圾。
删除前同样会留底，所以这次删除也可以再回滚。
"""


# 工具名常量也被 delegate/worker 白名单引用，改名要同步白名单与契约。
def build_file_tools(
    settings: Settings,
    sandbox: WslSandbox | None = None,
    *,
    allow_write: bool,
    write_scope: list[str] | None = None,
    read_cache: MutableMapping[str, bytes] | None = None,
    file_access: FileAccess | None = None,
    fs: Any | None = None,
    snapshots: Any | None = None,
    root: str | None = None,
) -> list[BaseTool]:
    """构造文件工具集合（读/列目录恒有；写类工具仅在 `allow_write` 时暴露）。

    参数：
    - `sandbox` / `root` / `fs`：决定文件系统后端；host 模式可注入 HostFs。
    - `snapshots`：留底存储；写前留底是“可回滚”红线。
    - `write_scope`：并发写 worker 的路径白名单，I/O 前强制校验。
    - `file_access`：统一读写抽象，默认基于 `fs` 的 `SandboxFileAccess`。

    本层只做路径守卫、留底与结构化产物，**不做安全等级判定**；放行与否由
    approval_gate 决定。任何写路径都先词法归一化，敏感/越界路径直接拒。
    """
    if root is None:
        if sandbox is None:
            raise ValueError("build_file_tools 需要 sandbox 或 root")
        root = resolve_workspace(settings, sandbox)
    if fs is None:
        if sandbox is None:
            raise ValueError("build_file_tools 需要 sandbox 或 fs")
        fs = SandboxFs(sandbox, root, cache=read_cache)
    if snapshots is None:
        if sandbox is None:
            raise ValueError("build_file_tools 需要 sandbox 或 snapshots")
        snapshots = SnapshotStore(
            sandbox,
            fs,
            root,
            manifest_root=settings.resolved_snapshot_manifest_dir,
        )
    access: FileAccess = file_access or SandboxFileAccess(fs, root)

    def _display(target: str) -> str:
        """把绝对路径转成示人的工作区相对路径；失败时退回原值。"""
        try:
            return access.relative_to_root(target)
        except Exception:  # noqa: BLE001 - 展示失败不影响操作
            return str(target)
    # 并发写 worker 的写时边界。None/空表示不限制（主 agent 的常规文件工具）。
    # 归一化与 orchestrator.graph 的 scope 口径保持一致：POSIX 相对路径、
    # 不带前导斜杠、目录不以 "/" 结尾。
    write_scope_norm = [
        str(item).strip().replace("\\", "/").strip("/")
        for item in (write_scope or [])
        if str(item).strip()
    ]
    # 喂进模型上下文的读上限
    max_bytes = settings.max_file_read_bytes
    # 「读出来改完再写回」的上限。这类读取的内容**不进上下文**（模型只看到 diff），
    # 用读限卡它属于口径错配：2MB 以上的文件就彻底改不了，模型只能退回 shell，
    # 而经 shell 的改动不留快照、无法回滚 —— 正好绕开「可回滚」这条底线。
    internal_max_bytes = MAX_OPERATIONAL_BYTES

    def _syntax_error(text: str, relpath: str) -> str:
        """`.py` 的语法预校验；有问题就返回一句可执行的说明，否则空串。

        **为什么在落盘前查**：原先的顺序是「先写下去 → review 事后 `ast.parse` →
        不合格再 repair 重做」，白烧一轮工具预算与一次模型往返。而语法错是这里
        **最便宜就能确定**的一类错误（纯解析、零依赖、零 I/O），没有必要等到事后。

        只查 `.py`：沙箱里只有 `python3`，别的语言查不了 —— 能确定做到的那一点，
        比做不到的承诺有用。

        **判据是「有没有变坏」，不是「是不是好的」**：调用点只在原文件本来就是
        合法的时候才拒。否则模型分步修一个已经坏掉的文件时会被自己的中间状态堵死。
        """
        if not relpath.endswith(".py"):
            return ""
        try:
            ast.parse(text, filename=relpath)
        except SyntaxError as exc:
            where = f"第 {exc.lineno} 行" if exc.lineno else "（无法定位行号）"
            return f"{where}：{exc.msg}"
        return ""

    def _reject(path: str, action: str, message: str) -> str:
        """被路径守卫/写保护拒绝：文件未被触碰，产物标 `rejected`。"""
        artifact = FileArtifact(path=path, action=action, ok=False, rejected=True)
        return pack(message, artifact)

    def _error(
        path: str,
        action: str,
        message: str,
        *,
        partial: bool = False,
    ) -> str:
        """普通失败（非拒绝）；`partial=True` 表示可能已留下部分改动。"""
        artifact = FileArtifact(
            path=path, action=action, ok=False, partial=partial
        )
        return pack(message, artifact)

    def _scope_allows_rel(relpath: str) -> bool:
        """相对路径是否落在 `write_scope` 内；空白名单表示不限制。"""
        if not write_scope_norm:
            return True
        rel = relpath.replace("\\", "/").lstrip("/")
        return any(
            rel == item or rel.startswith(item + "/")
            for item in write_scope_norm
        )

    def _scope_allows(target: str) -> bool:
        """绝对路径版本：先换算相对路径再判 `write_scope`。"""
        return _scope_allows_rel(_relpath(target, root))

    def _protected_reason(target: str) -> str | None:
        """命中写保护（如凭据/敏感配置文件）时返回原因，否则 None。"""
        return protected_write_reason(
            _relpath(target, root), settings.write_deny_globs
        )

    # ------------------------------------------------------------------
    # read
    # ------------------------------------------------------------------

    def _read(path: str, reason: str, offset: int | None = None, limit: int | None = None) -> str:
        """读取文本文件的窗口，返回带行号内容。

        安全边界：先词法归一化，再对路径与 realpath **各查一次**读保护；
        realpath 解析失败时 fail-closed，避免符号链接/悬空链接绕过。
        内容进上下文前逐行 `redact_secrets`，但 `file_edit` 仍按真实文件匹配。
        """
        # 词法归一化零 I/O。紧接着的 read_text 会完成 realpath 校验，
        # 再单独 resolve 一次等于为同一次读付两次 wsl.exe 进程启动。
        try:
            target = access.lexical(path)
        except SandboxPathError as exc:
            return _reject(path, "read", f"路径被拒绝：{exc}")

        protected = protected_read_reason(
            _display(target), settings.read_deny_globs
        )
        if protected:
            return _reject(path, "read", protected)

        # 词法路径可能是工作区内的符号链接（例如 safe.txt -> .env）。
        # 读保护必须看 realpath，否则链接会绕过保护。
        try:
            info = access.stat(target)
        except (SandboxFsError, SandboxPathError) as exc:
            # realpath 是这道保护**唯一**的依据。拿不到它时必须拒绝，而不是
            # 把 info 置 None 后继续读 —— 沙箱探活超时、脚本被掐断、输出无法
            # 解析都会走到这里，而它们的后果与「链接绕过」完全一致：未做
            # realpath 校验的内容直接进模型上下文。这里 fail-closed。
            note_silent_failure("file_read_stat")
            return _reject(
                path, "read", f"无法解析文件的真实路径，已拒绝读取：{exc}"
            )
        real_path = (
            str(info.get("real_path") or "")
            if isinstance(info, dict)
            else str(getattr(info, "real_path", "") or "")
        )
        if real_path:
            real_protected = protected_read_reason(
                _display(real_path), settings.read_deny_globs
            )
            if real_protected:
                return _reject(path, "read", real_protected)

        try:
            text = access.read_text(target, max_bytes=max_bytes)
        except SandboxPathError as exc:
            return _reject(path, "read", f"路径被拒绝：{exc}")
        except SandboxFsTooLarge as exc:
            # 只有这一种失败有退路，也只有 file_read 有 offset/limit。
            # 曾经任何错误都拼上这句，文件不存在时也让人去分段读。
            return _error(target, "read", f"{exc}。请用 offset/limit 分段读取。")
        except SandboxFsError as exc:
            return _error(target, "read", str(exc))
        except Exception as exc:  # noqa: BLE001 - 工具边界统一回灌错误
            return _error(target, "read", str(exc))

        lines = text.splitlines()
        total = len(lines)
        start = max((offset or 1) - 1, 0)
        count = limit if limit is not None else DEFAULT_READ_LINES
        window = lines[start : start + count]

        # 内容级兜底：路径规则覆盖不到的配置（例如 application.yml 里的
        # 数据库密码）也要在进入模型上下文前脱敏。file_edit 仍按真实文件
        # 匹配，所以模型只是看不到值，不会把脱敏占位符写回文件。
        numbered = "\n".join(
            f"{start + i + 1:>6}\t{redact_secrets(line)}"
            for i, line in enumerate(window)
        )
        header = f"文件 {_display(target)}（共 {total} 行"
        if window and (start or len(window) < total):
            header += f"，显示第 {start + 1}-{start + len(window)} 行"
        header += f"）\n{reason}"

        artifact = FileArtifact(
            path=_display(target),
            action="read",
            ok=True,
            lines_read=len(window),
            lines_total=total,
        )
        if window:
            return pack(f"{header}\n{numbered}", artifact)
        if total == 0:
            return pack(f"{header}\n（文件为空）", artifact)
        # 只有真的没有内容时才能说「空」：offset 越界时说成空文件，
        # 模型会以为该文件可以整份覆盖写入。
        return pack(
            f"{header}\n（从第 {start + 1} 行起没有内容可显示，该文件共 {total} 行，"
            f"未读取到任何内容）",
            artifact,
        )

    # ------------------------------------------------------------------
    # write
    # ------------------------------------------------------------------

    def _write(path: str, content: str, reason: str) -> str:
        """整体写入文件：越界/受保护/陈旧/语法坏都在落盘前拒绝。

        顺序是有意的：词法路径 → write_scope → 写保护 → 读取旧内容 →
        陈旧比较 → 语法预校验 → 一次调用完成留底+原子写入。
        """
        # 词法校验零 I/O：越界写在读任何东西之前就拒掉。
        try:
            target = fs.lexical(path)
        except SandboxPathError as exc:
            return _reject(path, "overwrite", f"路径被拒绝：{exc}")

        if not _scope_allows(target):
            return _reject(
                path,
                "overwrite",
                f"路径不在 write_scope 内：{_relpath(target, root)}。"
                f"允许写入：{', '.join(write_scope_norm)}",
            )
        protected = _protected_reason(target)
        if protected:
            return _reject(path, "overwrite", protected)

        # 一次调用拿到 realpath / 类型 / 大小 / 当前内容。新建时 original=None。
        cached = fs.cached_bytes(target)
        try:
            target, info, original = fs.read_for_update(
                target, max_bytes=internal_max_bytes
            )
        except SandboxPathError as exc:
            return _reject(path, "overwrite", f"路径被拒绝：{exc}")
        except SandboxFsTooLarge as exc:
            return _error(
                target,
                "overwrite",
                f"{exc}。无法读取原文件，拒绝覆盖。",
            )
        except SandboxFsError as exc:
            return _error(target, "overwrite", f"无法读取原文件，拒绝覆盖：{exc}")

        if _changed_since_read(cached, original):
            # 让下一次 file_read 真正回到磁盘，而不是继续返回旧缓存。
            fs.invalidate(target)
            return _error(target, "overwrite", _STALE_READ_MESSAGE)

        action = "overwrite" if info.exists else "create"
        # 语法预校验：**只在原文件本来就合法时**才拒（原本就坏的说明模型正在
        # 分步修它，中间状态不合法是正常的）。放在留底之前 —— 被拒的写入不该
        # 产生"回滚点"，否则 `.agent/backups/` 会被无谓的失败尝试塞满。
        relpath = _relpath(target, root)
        if not (original is not None and _syntax_error(original, relpath)):
            problem = _syntax_error(content, relpath)
            if problem:
                return _error(
                    target,
                    action,
                    f"语法错误，已拒绝写入（文件未改动）：{problem}。"
                    f"请修正后重新提交完整内容 —— 需要分步改一个已经坏掉的文件时，"
                    f"先把它改回合法状态。",
                )

        # 留底与目标写入合并成一次沙箱调用（write_many 内部 temp+rename）。
        # 新建也留底：写入 `.absent` 标记，回滚时据此删除文件。
        try:
            snapshot_id = snapshots.write_with_snapshot(
                target,
                content,
                original or "",
                existed=info.exists,
            )
        except (SandboxFsError, SandboxPathError) as exc:
            return _error(target, action, f"写入失败（已中止）：{exc}")
        written = len(content.encode("utf-8"))

        diff = unified_diff(original or "", content, _relpath(target, root))
        added, removed = count_changes(diff)
        verb = "已覆盖" if action == "overwrite" else "已创建"
        note = f"（备份 {snapshot_id}）" if snapshot_id else ""
        artifact = FileArtifact(
            path=_relpath(target, root),
            action=action,
            ok=True,
            bytes_written=written,
            added=added,
            removed=removed,
            diff=diff,
            snapshot_id=snapshot_id,
        )
        text = f"[文件] {reason}\n{verb} {_relpath(target, root)}，{written} 字节{note}"
        return pack(f"{text}\n{diff}" if diff else text, artifact)

    # ------------------------------------------------------------------
    # edit
    # ------------------------------------------------------------------

    def _edit(
        path: str,
        old_string: str,
        new_string: str,
        reason: str,
        replace_all: bool = False,
    ) -> str:
        """精确字符串替换；old_string 0 次或多于 1 次都拒绝并说明原因。

        与 `_write` 共用同样的守卫顺序；编辑结果与原文都做语法预校验，
        且仅在原文件本来合法时才因语法错误拒绝（允许模型分步修复坏文件）。
        """
        # 空 old_string 会命中 `str.replace("", x)` 的逐字符插入语义
        # （`"ab".count("") == 3`，能让唯一性检查失效），必须在这里挡下。
        # schema 上的 min_length=1 是第一道，这里是直接调用时的兜底。
        if not old_string:
            return _error(path, "edit", "old_string 不能为空，未做任何修改。")
        try:
            target = fs.lexical(path)
        except SandboxPathError as exc:
            return _reject(path, "edit", f"路径被拒绝：{exc}")

        if not _scope_allows(target):
            return _reject(
                path,
                "edit",
                f"路径不在 write_scope 内：{_relpath(target, root)}。"
                f"允许写入：{', '.join(write_scope_norm)}",
            )
        protected = _protected_reason(target)
        if protected:
            return _reject(path, "edit", protected)

        cached = fs.cached_bytes(target)
        try:
            target, info, original = fs.read_for_update(
                target, max_bytes=internal_max_bytes
            )
        except SandboxPathError as exc:
            return _reject(path, "edit", f"路径被拒绝：{exc}")
        except SandboxFsTooLarge as exc:
            # 这里不能沿用 file_read 那句「请用 offset/limit 分段读取」——
            # file_edit 没有这两个参数，那么说只会把模型推向 shell
            return _error(
                target,
                "edit",
                f"{exc}。file_edit 需要整份读出、精确替换后再写回，改不了这么大的文件。"
                f"可以退回 shell 修改，但经 shell 的改动不留快照、无法回滚。",
            )
        except SandboxFsError as exc:
            return _error(target, "edit", str(exc))

        if not info.exists or original is None:
            return _error(
                target,
                "edit",
                f"{_relpath(target, root)} 不存在，无法编辑；请用 file_write 创建。",
            )
        if _changed_since_read(cached, original):
            fs.invalidate(target)
            return _error(target, "edit", _STALE_READ_MESSAGE)

        hits = original.count(old_string)
        if hits == 0:
            return _error(
                target,
                "edit",
                f"old_string 在 {_relpath(target, root)} 中未出现，未做任何修改。"
                f"请先用 {READ_TOOL_NAME} 读取文件，确认要替换的原文逐字符一致。",
            )
        if hits > 1 and not replace_all:
            shown = _relpath(target, root)
            return _error(
                target,
                "edit",
                f"old_string 在 {shown} 中出现了 {hits} 次，无法确定改哪一处，未做任何修改。"
                f"请把 old_string 扩展到包含上下文的唯一片段，或显式设置 replace_all=true。",
            )
        if old_string == new_string:
            return _error(target, "edit", "old_string 与 new_string 相同，无需修改。")

        updated = original.replace(old_string, new_string) if replace_all else original.replace(
            old_string, new_string, 1
        )

        # 语法预校验：同样只在原文件**本来就合法**时才拒 ——
        # 模型分步修一个已经坏掉的文件时，中间状态不合法是正常的。
        relpath = _relpath(target, root)
        if not _syntax_error(original, relpath):
            problem = _syntax_error(updated, relpath)
            if problem:
                return _error(
                    target,
                    "edit",
                    f"语法错误，已拒绝修改（文件未改动）：{problem}。"
                    f"一次编辑之后的文件必须是合法 Python —— 需要跨多处改动时，"
                    f"把 old_string 扩展到覆盖整段、一次改完。",
                )

        # 留底与目标写入合并成一次沙箱调用。
        try:
            snapshot_id = snapshots.write_with_snapshot(
                target, updated, original, existed=True
            )
        except (SandboxFsError, SandboxPathError) as exc:
            return _error(target, "edit", f"写入失败（已中止）：{exc}")

        diff = unified_diff(original, updated, _relpath(target, root))
        added, removed = count_changes(diff)
        scope = f"{hits} 处" if replace_all else "1 处"
        artifact = FileArtifact(
            path=_relpath(target, root),
            action="edit",
            ok=True,
            bytes_written=len(updated.encode("utf-8")),
            added=added,
            removed=removed,
            diff=diff,
            snapshot_id=snapshot_id,
        )
        text = (
            f"[文件] {reason}\n已修改 {_relpath(target, root)}（{scope}，"
            f"+{added} -{removed}，备份 {snapshot_id}）\n{diff}"
        )
        return pack(text, artifact)

    def _edit_many(edits: list[Any], reason: str) -> str:
        """批量精确替换：先全量校验并算出结果，再用一次 write_many 落盘。"""
        states: dict[str, dict[str, Any]] = {}

        def failure(message: str, *, partial: bool = False) -> str:
            """构造编辑失败的工具返回与调用产物，可标记部分完成。"""
            return pack(
                message,
                CallArtifact(
                    tool=EDIT_MANY_TOOL_NAME,
                    ok=False,
                    partial=partial,
                    files=[
                        _relpath(item, root) for item in sorted(states)
                    ],
                ),
            )

        for index, raw in enumerate(edits, start=1):
            if hasattr(raw, "model_dump"):
                edit = raw.model_dump()
            else:
                edit = dict(raw or {})
            path = str(edit.get("path", ""))
            old = str(edit.get("old_string", ""))
            new = str(edit.get("new_string", ""))
            replace_all = bool(edit.get("replace_all", False))
            if not old:
                return failure(f"第 {index} 条编辑的 old_string 为空。")

            try:
                target = fs.lexical(path)
            except SandboxPathError as exc:
                return failure(f"第 {index} 条编辑路径被拒绝：{exc}")
            if not _scope_allows(target):
                return failure(
                    f"第 {index} 条编辑路径不在 write_scope 内："
                    f"{_relpath(target, root)}"
                )
            protected = _protected_reason(target)
            if protected:
                return failure(f"第 {index} 条编辑被拒绝：{protected}")

            state = states.get(target)
            if state is None:
                cached = fs.cached_bytes(target)
                try:
                    _, info, original = fs.read_for_update(
                        target, max_bytes=internal_max_bytes
                    )
                except SandboxPathError as exc:
                    return failure(
                        f"第 {index} 条编辑路径被拒绝：{exc}"
                    )
                except SandboxFsError as exc:
                    return failure(f"第 {index} 条编辑读取失败：{exc}")
                if not info.exists or original is None:
                    return failure(
                        f"第 {index} 条编辑的文件不存在："
                        f"{_relpath(target, root)}"
                    )
                if _changed_since_read(cached, original):
                    fs.invalidate(target)
                    return failure(
                        f"第 {index} 条编辑：{_relpath(target, root)} "
                        f"在读取后被其他进程修改。{_STALE_READ_MESSAGE}"
                    )
                state = {
                    "target": target,
                    "original": original,
                    "current": original,
                }
                states[target] = state

            current = state["current"]
            hits = current.count(old)
            if hits == 0:
                return failure(
                    f"第 {index} 条编辑：old_string 在 "
                    f"{_relpath(target, root)} 中未出现，整批未修改。"
                )
            if hits > 1 and not replace_all:
                return failure(
                    f"第 {index} 条编辑：old_string 在 "
                    f"{_relpath(target, root)} 中出现了 {hits} 次，"
                    "请扩展上下文或设置 replace_all=true，整批未修改。"
                )
            if old == new:
                return failure(f"第 {index} 条编辑的 old/new 相同。")
            state["current"] = (
                current.replace(old, new)
                if replace_all
                else current.replace(old, new, 1)
            )

        entries: list[tuple[str, str, str, bool]] = []
        for target, state in states.items():
            updated = state["current"]
            original = state["original"]
            if updated == original:
                continue
            relpath = _relpath(target, root)
            if not _syntax_error(original, relpath):
                problem = _syntax_error(updated, relpath)
                if problem:
                    return failure(
                        f"语法错误，整批未修改：{relpath}：{problem}"
                    )
            entries.append((target, updated, original, True))

        if not entries:
            return failure("所有编辑都没有产生实际改动，未写盘。")

        try:
            snapshot_ids = snapshots.write_many_with_snapshots(entries)
        except (SandboxFsError, SandboxPathError) as exc:
            # 回滚失败意味着磁盘上可能留下半批改动；必须让调用方置 dirty。
            return failure(
                f"批量写入失败（已中止）：{exc}",
                partial="ROLLBACK_FAILED=" in str(exc),
            )

        blocks: list[str] = []
        artifact_files: list[str] = []
        file_changes: list[dict[str, Any]] = []
        total_added = 0
        total_removed = 0
        for target, updated, original, _existed in entries:
            relpath = _relpath(target, root)
            diff = unified_diff(original, updated, relpath)
            added, removed = count_changes(diff)
            total_added += added
            total_removed += removed
            artifact_files.append(relpath)
            snapshot_id = snapshot_ids.get(target, "")
            file_changes.append(
                {
                    "path": relpath,
                    "action": "edit",
                    "added": added,
                    "removed": removed,
                    "diff": diff,
                    "snapshot_id": snapshot_id,
                }
            )
            blocks.append(f"- {relpath}（备份 {snapshot_id}）\n{diff}")
        artifact = CallArtifact(
            tool=EDIT_MANY_TOOL_NAME,
            ok=True,
            files=artifact_files,
            diff="\n".join(blocks),
            file_changes=file_changes,
        )
        text = (
            f"[文件] {reason}\n批量修改 {len(entries)} 个文件"
            f"（+{total_added} -{total_removed}）\n" + "\n".join(blocks)
        )
        return pack(text, artifact)

    # ------------------------------------------------------------------
    # restore
    # ------------------------------------------------------------------

    def _restore(
        reason: str, path: str | None = None, snapshot_id: str | None = None
    ) -> str:
        """把文件回滚到某个快照；回滚前先给当前内容留底，因此可再回滚。

        选择顺序：`snapshot_id`（可配合 path 过滤）> path 最近留底 > 全局最近一次。
        回滚仍受 `write_scope` 约束；新建文件的留底是 `.absent`，还原即删除。
        """
        entry = None
        if snapshot_id:
            wanted = None
            if path:
                try:
                    # 只为拿到与快照条目同一口径的相对路径做比对，
                    # 词法归一化就够 —— resolve 会为它多跑一趟 wsl.exe
                    wanted = _relpath(fs.lexical(path), root).lstrip("/")
                except SandboxPathError as exc:
                    return _reject(path, "restore", f"路径被拒绝：{exc}")
            entry = snapshots.find(snapshot_id, wanted)
            if entry is None:
                return _error(
                    path or snapshot_id,
                    "restore",
                    f"找不到快照 {snapshot_id}"
                    + (f" 中与 {wanted} 匹配的文件。" if wanted else "。"),
                )
        elif path:
            try:
                # 同上：只需要比对的口径，不需要沙箱里那次 realpath 校验
                target = fs.lexical(path)
            except SandboxPathError as exc:
                return _reject(path, "restore", f"路径被拒绝：{exc}")
            entry = snapshots.latest_for(target)
            if entry is None:
                return _error(
                    target, "restore", f"{_relpath(target, root)} 没有任何留底，无法回滚。"
                )
        else:
            entries = snapshots.list(limit=1)
            if not entries:
                return _error("", "restore", "工作区里还没有任何快照，无法回滚。")
            entry = entries[0]

        if not _scope_allows_rel(entry.path):
            return _reject(
                entry.path,
                "restore",
                f"快照路径不在 write_scope 内：{entry.path}。"
                f"允许写入：{', '.join(write_scope_norm)}",
            )

        result = snapshots.restore(entry)
        if not result.ok:
            return _error(result.path, "restore", result.message)

        artifact = FileArtifact(
            path=result.path,
            action="restore" if result.diff else "restore-noop",
            ok=True,
            added=result.added,
            removed=result.removed,
            diff=result.diff,
            snapshot_id=result.snapshot_id,
        )
        note = (
            f"（回滚前的状态已留底为 {result.undo_snapshot_id}）"
            if result.undo_snapshot_id
            else ""
        )
        text = f"[文件] {reason}\n{result.message}{note}"
        return pack(f"{text}\n{result.diff}" if result.diff else text, artifact)

    def _move_or_copy(
        source: str,
        destination: str,
        reason: str,
        *,
        overwrite: bool,
        move: bool,
    ) -> str:
        """移动或复制普通文件；源/目标都需在 write_scope 且非受保护路径。

        两文件都做陈旧检查。移动先写目标再删源；删源失败会尝试回滚目标，
        回滚失败时产物标 `partial`，调用方必须当作可能脏。
        """
        action = "move" if move else "copy"
        try:
            src = fs.lexical(source)
            dst = fs.lexical(destination)
        except SandboxPathError as exc:
            return _reject(source, action, f"路径被拒绝：{exc}")
        if src == dst:
            return _error(dst, action, "源路径与目标路径相同，未做任何修改。")
        for candidate in (src, dst):
            if not _scope_allows(candidate):
                return _reject(
                    source,
                    action,
                    f"路径不在 write_scope 内：{_relpath(candidate, root)}。"
                    f"允许写入：{', '.join(write_scope_norm)}",
                )
            protected = _protected_reason(candidate)
            if protected:
                return _reject(source, action, protected)

        src_cached = fs.cached_bytes(src)
        try:
            _, src_info, src_text = fs.read_for_update(
                src, max_bytes=internal_max_bytes
            )
        except (SandboxPathError, SandboxFsError) as exc:
            return _error(src, action, f"无法读取源文件：{exc}")
        if not src_info.exists or src_text is None:
            return _error(src, action, f"源文件不存在：{_relpath(src, root)}")
        if _changed_since_read(src_cached, src_text):
            fs.invalidate(src)
            return _error(src, action, _STALE_READ_MESSAGE)

        dst_cached = fs.cached_bytes(dst)
        try:
            _, dst_info, dst_text = fs.read_for_update(
                dst, max_bytes=internal_max_bytes
            )
        except (SandboxPathError, SandboxFsError) as exc:
            return _error(dst, action, f"无法读取目标路径：{exc}")
        if dst_info.exists:
            if not overwrite:
                return _error(
                    dst,
                    action,
                    f"目标已存在：{_relpath(dst, root)}。"
                    "如确需覆盖，请显式设置 overwrite=true（覆盖前会留底）。",
                )
            if _changed_since_read(dst_cached, dst_text):
                fs.invalidate(dst)
                return _error(dst, action, _STALE_READ_MESSAGE)

        source_snapshot = ""
        try:
            if move:
                # 源留底 + 目标留底 + 目标写入合并成一次 write_many。
                source_snapshot, dest_snapshot = snapshots.move_with_snapshot(
                    src,
                    dst,
                    src_text,
                    dst_text or "",
                    dest_existed=dst_info.exists,
                )
            else:
                dest_snapshot = snapshots.write_with_snapshot(
                    dst,
                    src_text,
                    dst_text or "",
                    existed=dst_info.exists,
                )
        except (SandboxFsError, SandboxPathError) as exc:
            return _error(dst, action, f"写入目标失败：{exc}")

        if move:
            try:
                # 源文件已经读过、确认是普通文件，跳过重复 stat。
                fs.remove(src, known_file=True)
            except (SandboxFsError, SandboxPathError) as exc:
                # 目标已经写入；删源失败时必须回滚目标，避免“复制成功了
                # 却报告失败，同时源和目标都在”的半成品状态。
                rollback_error = ""
                try:
                    if dst_info.exists:
                        fs.write_text(dst, dst_text or "")
                    else:
                        fs.remove(dst, known_file=True)
                except (SandboxFsError, SandboxPathError) as rollback_exc:
                    rollback_error = str(rollback_exc)
                detail = (
                    f"已尝试回滚目标，但回滚失败：{rollback_error}"
                    if rollback_error
                    else "已回滚目标，未留下半成品"
                )
                return _error(
                    dst,
                    action,
                    f"删除源文件失败：{exc}；{detail}。"
                    f"源文件仍在 {_relpath(src, root)}，请确认后重试。",
                    partial=bool(rollback_error),
                )

        diff = unified_diff("", src_text, _relpath(dst, root))
        added, removed = count_changes(diff)
        note = f"（源留底 {source_snapshot}）" if source_snapshot else ""
        artifact = FileArtifact(
            path=_relpath(dst, root),
            action=action,
            ok=True,
            bytes_written=len(src_text.encode("utf-8")),
            added=added,
            removed=removed,
            diff=diff,
            snapshot_id=source_snapshot or dest_snapshot,
        )
        verb = "已移动" if move else "已复制"
        text = (
            f"[文件] {reason}\n{verb} {_relpath(src, root)} → "
            f"{_relpath(dst, root)}（目标留底 {dest_snapshot}）{note}"
        )
        return pack(f"{text}\n{diff}" if diff else text, artifact)

    def _delete(path: str, reason: str) -> str:
        """删除普通文件；删除前留底，失败/陈旧/越界都不触碰文件。"""
        try:
            target = fs.lexical(path)
        except SandboxPathError as exc:
            return _reject(path, "delete", f"路径被拒绝：{exc}")
        if not _scope_allows(target):
            return _reject(
                path,
                "delete",
                f"路径不在 write_scope 内：{_relpath(target, root)}。"
                f"允许写入：{', '.join(write_scope_norm)}",
            )
        protected = _protected_reason(target)
        if protected:
            return _reject(path, "delete", protected)

        cached = fs.cached_bytes(target)
        try:
            _, info, original = fs.read_for_update(
                target, max_bytes=internal_max_bytes
            )
        except (SandboxPathError, SandboxFsError) as exc:
            return _error(target, "delete", f"无法读取文件：{exc}")
        if not info.exists or original is None:
            return _error(target, "delete", f"文件不存在：{_relpath(target, root)}")
        if _changed_since_read(cached, original):
            fs.invalidate(target)
            return _error(target, "delete", _STALE_READ_MESSAGE)

        try:
            snapshot_id = snapshots.save(target, original)
            fs.remove(target, known_file=True)
        except (SandboxFsError, SandboxPathError) as exc:
            return _error(target, "delete", f"删除失败：{exc}")

        removed = len(original.splitlines())
        artifact = FileArtifact(
            path=_relpath(target, root),
            action="delete",
            ok=True,
            removed=removed,
            snapshot_id=snapshot_id,
        )
        text = (
            f"[文件] {reason}\n已删除 {_relpath(target, root)}"
            f"（备份 {snapshot_id}，可用 file_restore 恢复）"
        )
        return pack(text, artifact)

    def _mkdir(path: str, reason: str) -> str:
        """创建目录（含父目录）；越界或受保护路径不创建。"""
        try:
            target = fs.lexical(path)
        except SandboxPathError as exc:
            return _reject(path, "mkdir", f"路径被拒绝：{exc}")
        if not _scope_allows(target):
            return _reject(
                path,
                "mkdir",
                f"路径不在 write_scope 内：{_relpath(target, root)}。"
                f"允许写入：{', '.join(write_scope_norm)}",
            )
        protected = _protected_reason(target)
        if protected:
            return _reject(path, "mkdir", protected)
        try:
            fs.mkdir(target)
        except (SandboxPathError, SandboxFsError) as exc:
            return _error(target, "mkdir", f"创建目录失败：{exc}")
        artifact = FileArtifact(
            path=_relpath(target, root), action="mkdir", ok=True
        )
        return pack(
            f"[文件] {reason}\n已创建目录 {_relpath(target, root)}",
            artifact,
        )

    def _list_dir(
        path: str = ".",
        max_depth: int = 1,
        limit: int = 200,
        reason: str = "",
    ) -> str:
        """按深度/条目上限列出目录（类型 + 相对路径），不跟随越界路径。"""
        try:
            target = access.lexical(path)
        except SandboxPathError as exc:
            return _reject(path, "list", f"路径被拒绝：{exc}")
        try:
            entries = access.list_dir(
                target, max_depth=max_depth, limit=limit
            )
        except (SandboxPathError, SandboxFsError) as exc:
            return _error(target, "list", str(exc))
        except Exception as exc:  # noqa: BLE001 - 工具边界统一回灌错误
            return _error(target, "list", str(exc))
        kind_label = {"d": "DIR ", "f": "FILE", "l": "LINK"}
        lines = [
            f"{kind_label.get(kind, kind)} {rel}"
            for kind, rel in entries
        ]
        body = "\n".join(lines) if lines else "（空目录）"
        artifact = FileArtifact(
            path=_display(target),
            action="list",
            ok=True,
            lines_read=len(lines),
        )
        return pack(
            f"[文件] {reason}\n列出 {_display(target)}"
            f"（{len(lines)} 项）\n{body}",
            artifact,
        )

    tools: list[BaseTool] = [
        StructuredTool.from_function(
            func=_read, name=READ_TOOL_NAME, description=READ_DESCRIPTION, args_schema=ReadInput
        ),
        StructuredTool.from_function(
            func=_list_dir,
            name=LIST_TOOL_NAME,
            description=(
                "列出工作区目录内容（类型 + 相对路径），不递归时可快速了解结构。只读。"
            ),
            args_schema=ListDirInput,
        ),
    ]
    if allow_write:
        tools += [
            StructuredTool.from_function(
                func=_write,
                name=WRITE_TOOL_NAME,
                description=WRITE_DESCRIPTION,
                args_schema=WriteInput,
            ),
            StructuredTool.from_function(
                func=_edit,
                name=EDIT_TOOL_NAME,
                description=EDIT_DESCRIPTION,
                args_schema=EditInput,
            ),
            StructuredTool.from_function(
                func=_edit_many,
                name=EDIT_MANY_TOOL_NAME,
                description=(
                    "一次提交多条精确替换（可跨多个文件，最多 20 条）。"
                    "所有编辑先全量校验，任一失败则整批不写盘；每个文件单独留底。"
                ),
                args_schema=EditManyInput,
            ),
            StructuredTool.from_function(
                func=_restore,
                name=RESTORE_TOOL_NAME,
                description=RESTORE_DESCRIPTION,
                args_schema=RestoreInput,
            ),
            StructuredTool.from_function(
                func=lambda source, destination, reason, overwrite=False: _move_or_copy(
                    source,
                    destination,
                    reason,
                    overwrite=overwrite,
                    move=True,
                ),
                name=MOVE_TOOL_NAME,
                description=(
                    "移动/重命名工作区内的文件。源文件会先留底，目标已存在时需 "
                    "overwrite=true。只支持普通文件。"
                ),
                args_schema=MoveInput,
            ),
            StructuredTool.from_function(
                func=lambda source, destination, reason, overwrite=False: _move_or_copy(
                    source,
                    destination,
                    reason,
                    overwrite=overwrite,
                    move=False,
                ),
                name=COPY_TOOL_NAME,
                description=(
                    "复制工作区内的文件。目标已存在时需 overwrite=true，覆盖前会留底。"
                ),
                args_schema=CopyInput,
            ),
            StructuredTool.from_function(
                func=_delete,
                name=DELETE_TOOL_NAME,
                description=(
                    "删除工作区内的普通文件。删除前会留底，可用 file_restore 恢复。"
                    "删除需要用户确认。"
                ),
                args_schema=DeleteInput,
            ),
            StructuredTool.from_function(
                func=_mkdir,
                name=MKDIR_TOOL_NAME,
                description="创建工作区内的目录（自动创建父目录）。",
                args_schema=MkdirInput,
            ),
        ]
    return tools
