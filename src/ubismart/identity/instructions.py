"""分层项目指令：`AGENTS.md` / `CLAUDE.md`。

长期记忆（`.agent/memory.md`）记的是**事实与约定**；项目指令文件记的是
**执行规则**（怎么构建、哪些目录不要碰、提交格式）。两者来源不同、生命周期
不同，混在一个扁平文件里会越来越难维护。

发现策略：经 `SandboxFs.find_files` 一次扫描工作区（限深度、排除重目录），
按路径深度排序后合并 —— 越靠近文件的指令越具体，放在后面，让模型最后读到。
每个文件有字符上限，总量也有上限，避免把上下文挤爆。
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass

from ubismart.sandbox.fs import SandboxFs, SandboxFsError
from ubismart.sandbox.pathguard import SandboxPathError
from ubismart.sandbox.wsl_exec import WslSandbox

INSTRUCTION_FILENAMES = ("AGENTS.md", "CLAUDE.md")
MAX_FILE_CHARS = 8_000
MAX_TOTAL_CHARS = 24_000
MAX_FILES = 12
MAX_DEPTH = 4
EXCLUDED_DIRS = (".git", ".agent", ".venv", "venv", "node_modules", "__pycache__", "dist", "build")

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FILE_HEADER_RE = re.compile(r"(?m)^###\s+(.+?)\s*$")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")
_SAFETY_HINTS = (
    "安全",
    "审批",
    "禁止",
    "禁区",
    "权限",
    "密钥",
    "凭据",
    "沙箱",
    "不变量",
    "数据删除",
    "fail closed",
    "路径",
)
_STEP_HINTS = {
    "explore": ("读", "检索", "搜索", "定位", "探索", "file_read", "search"),
    "implement": (
        "修改",
        "写入",
        "编辑",
        "实现",
        "测试",
        "验证",
        "file_edit",
        "file_write",
    ),
    "verify": ("测试", "验证", "构建", "test", "build"),
    "review": ("审查", "review", "风险", "lint"),
    "plan": ("规划", "计划", "任务", "planner"),
    "respond": ("回答", "答复", "输出格式"),
}


@dataclass(frozen=True, slots=True)
class InstructionChunk:
    """一份指令文件按 Markdown 标题切出的一块。

    `file` 是工作区相对路径，`heading` 是标题栈拼出的层级路径，
    `level` 是最末级标题的层级，用于排序与去重。
    """

    file: str
    heading: str
    text: str
    level: int = 1


def parse_instruction_chunks(text: str, file: str) -> list[InstructionChunk]:
    """按 Markdown 标题把一份指令切成块；标题栈保留层级。"""
    chunks: list[InstructionChunk] = []
    stack: list[tuple[int, str]] = []
    current_heading = ""
    current_level = 0
    buffer: list[str] = []

    def flush() -> None:
        """把当前缓冲写成一个块并清空缓冲。"""
        body = "\n".join(buffer).strip()
        if body:
            chunks.append(
                InstructionChunk(
                    file=file,
                    heading=current_heading,
                    text=body,
                    level=current_level,
                )
            )

    for line in text.splitlines():
        match = _HEADING_RE.match(line)
        if match:
            flush()
            buffer = [line]
            level = len(match.group(1))
            heading = match.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading))
            current_heading = " > ".join(item[1] for item in stack)
            current_level = level
            continue
        buffer.append(line)
    flush()
    return chunks


def _tokens(text: str) -> set[str]:
    """把文本切成小写 token 集合；中文按单字切，便于后续粗粒度匹配。"""
    return set(_TOKEN_RE.findall(str(text or "").lower()))


def _path_tokens(paths: list[str] | None) -> set[str]:
    """把任务路径展开成用于打分的 token（全路径、各级目录名、去扩展名的词干）。"""
    tokens: set[str] = set()
    for path in paths or []:
        text = str(path).strip().replace("\\", "/").lstrip("./")
        if not text:
            continue
        tokens.add(text.lower())
        for part in text.split("/"):
            if part:
                tokens.add(part.lower())
                stem = posixpath.splitext(part)[0]
                if stem:
                    tokens.add(stem.lower())
    return tokens


def _chunk_score(
    chunk: InstructionChunk,
    *,
    path_tokens: set[str],
    step_tokens: set[str],
    query_tokens: set[str],
) -> int:
    """给一块指令打分：命中任务路径权重最高，其次步骤类型，再次用户查询词。"""
    haystack = f"{chunk.heading}\n{chunk.text}".lower()
    score = 0
    score += 3 * sum(1 for token in path_tokens if token in haystack)
    score += 2 * sum(1 for token in step_tokens if token in haystack)
    score += sum(1 for token in query_tokens if token in haystack)
    return score


def _seed_selected(
    root_chunks: list[InstructionChunk],
) -> list[InstructionChunk]:
    """根指令里始终保留安全规则与第一条，避免被检索裁剪掉。"""
    safety = [
        chunk
        for chunk in root_chunks
        if any(
            hint in f"{chunk.heading}\n{chunk.text}".lower()
            for hint in _SAFETY_HINTS
        )
    ]
    selected: list[InstructionChunk] = list(safety)
    if root_chunks and root_chunks[0] not in selected:
        selected.append(root_chunks[0])
    return selected


def select_instruction_text(
    full_text: str,
    *,
    paths: list[str] | None = None,
    step_kind: str = "",
    query: str = "",
    max_chars: int = 6_000,
) -> str:
    """从完整指令里检索与任务/步骤相关的块；根安全规则始终保留。"""
    text = str(full_text or "").strip()
    if not text or max_chars <= 0 or len(text) <= max_chars:
        return text

    chunks: list[InstructionChunk] = []
    headers = list(_FILE_HEADER_RE.finditer(text))
    for index, match in enumerate(headers):
        file = match.group(1).strip()
        start = match.end()
        end = (
            headers[index + 1].start()
            if index + 1 < len(headers)
            else len(text)
        )
        chunks.extend(
            parse_instruction_chunks(text[start:end].strip(), file)
        )
    if not headers:
        chunks = parse_instruction_chunks(text, "AGENTS.md")
    if not chunks:
        return text

    root_chunks = [chunk for chunk in chunks if "/" not in chunk.file]
    selected = _seed_selected(root_chunks)

    path_tokens = _path_tokens(paths)
    step_tokens = set(_STEP_HINTS.get(step_kind, ()))
    query_tokens = _tokens(query)
    candidates = [
        chunk
        for chunk in chunks
        if chunk not in selected
    ]
    scored = sorted(
        (
            (_chunk_score(
                chunk,
                path_tokens=path_tokens,
                step_tokens=step_tokens,
                query_tokens=query_tokens,
            ), chunk)
            for chunk in candidates
        ),
        key=lambda item: (-item[0], item[1].file.count("/"), item[1].file),
    )

    total = sum(len(chunk.text) for chunk in selected)
    for score, chunk in scored:
        if score <= 0:
            continue
        if total + len(chunk.text) > max_chars:
            continue
        selected.append(chunk)
        total += len(chunk.text)

    selected.sort(key=lambda chunk: (chunk.file, chunk.heading))
    lines: list[str] = [
        "项目指令（与当前任务相关；根安全规则始终保留）："
    ]
    current_file = ""
    for chunk in selected:
        if chunk.file != current_file:
            lines.append(f"\n### {chunk.file}")
            current_file = chunk.file
        lines.append(chunk.text)
    return "\n".join(lines)


def _truncate(text: str, limit: int) -> str:
    """超出字符上限时截断，并附上「请直接读取原文件」的提示，避免误以为完整。"""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…（指令文件过长已截断，请直接读取原文件）"


def _root_instruction_paths(fs: SandboxFs) -> list[str]:
    """扫描失败时的兜底：至少检查工作区根目录，不全盘丢失。"""
    found: list[str] = []
    for name in INSTRUCTION_FILENAMES:
        try:
            if fs.stat(name).exists:
                found.append(name)
        except (SandboxFsError, SandboxPathError):
            continue
    return found


def discover_instruction_paths(
    sandbox: WslSandbox,
    root: str,
    *,
    limit: int = MAX_FILES,
) -> list[str]:
    """返回工作区内的指令文件相对路径（深度浅的在前）。

    走 `SandboxFs.find_files` 而不是自己拼 `find`：指令文件的内容会直接进
    模型上下文，这条路径不该同时握着"任意命令"的能力（TD-034）。
    """
    fs = SandboxFs(sandbox, root)
    try:
        paths = fs.find_files(
            INSTRUCTION_FILENAMES,
            max_depth=MAX_DEPTH,
            exclude_dirs=EXCLUDED_DIRS,
            limit=max(limit * 4, MAX_FILES * 20),
        )
    except (SandboxFsError, SandboxPathError):
        return _root_instruction_paths(fs)
    paths = [rel for rel in paths if rel and not rel.startswith("./")]
    # 浅层指令先注入，深层/具体指令后注入（后者覆盖前者）
    paths.sort(key=lambda p: (p.count("/"), p))
    return paths[:limit]


def _select_instruction_paths(
    discovered: list[str],
    paths: list[str] | None,
    *,
    max_files: int,
) -> list[str]:
    """按任务路径挑选指令：根规则 + 目标路径的各级祖先指令。"""
    if paths is None:
        return discovered[:max_files]
    targets = [
        str(path).strip().replace("\\", "/").lstrip("./").rstrip("/")
        for path in paths
        if str(path).strip()
    ]
    selected: list[str] = []
    for rel in discovered:
        directory = posixpath.dirname(rel)
        if not directory:
            # 根目录指令对所有任务都适用（安全/工具约定）。
            selected.append(rel)
            continue
        if any(
            target == directory or target.startswith(directory + "/")
            for target in targets
        ):
            selected.append(rel)
    # 保留浅层在前；去重后按上限截断。
    return list(dict.fromkeys(selected))[:max_files]


def load_project_instructions(
    sandbox: WslSandbox,
    root: str,
    *,
    trusted: bool = True,
    paths: list[str] | None = None,
    max_total_chars: int = MAX_TOTAL_CHARS,
    max_files: int = MAX_FILES,
) -> str:
    """读取并合并分层指令；没有文件时返回空串。

    `paths` 为 None 时保持旧行为（全量合并）。传入任务路径时只注入根规则
    与这些路径的各级祖先目录指令，避免每个 worker 重复携带整棵树的规则。

    `trusted=False` 用于不可信仓库：AGENTS.md/CLAUDE.md 是**仓库内容**，
    不能当成宿主指令注入，否则提示注入可以直接改写 agent 行为。
    """
    if not trusted:
        return ""
    fs = SandboxFs(sandbox, root)
    discovered = discover_instruction_paths(
        sandbox,
        root,
        limit=max(max_files, MAX_FILES * 20) if paths is not None else max_files,
    )
    selected = _select_instruction_paths(
        discovered, paths, max_files=max_files
    )
    sections: list[str] = []
    total = 0
    for rel in selected:
        try:
            text = fs.read_text(rel, max_bytes=MAX_FILE_CHARS * 4)
        except (SandboxFsError, SandboxPathError):
            continue
        text = _truncate(text, MAX_FILE_CHARS)
        if not text:
            continue
        block = f"### {rel}\n{text}"
        if total + len(block) > max_total_chars:
            break
        sections.append(block)
        total += len(block)
    if not sections:
        return ""
    return (
        "项目指令（仓库内的 AGENTS.md / CLAUDE.md；越靠后的越具体，必须遵守）：\n"
        + "\n\n".join(sections)
    )
