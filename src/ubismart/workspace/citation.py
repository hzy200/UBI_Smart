"""子智能体引用的宿主校验。

只读探索/审查的子智能体必须给出 `path:line` 证据。宿主的校验不能只看
“路径存在”：行号越界、指向空行、或 note 里的关键符号根本不在文件中，
都说明这条引用不可信。这里做一个确定性的最小校验：

1. 路径必须存在且是普通文件；
2. 行号必须在 `1..行数` 之间（`line=0` 不再算“已验证”）；
3. 该行不能是空行；
4. note 里出现代码型标识符时，至少一个出现在文件正文里。

文件超过 `MAX_CITE_BYTES` 时只做行号非负校验（不整文件读入），避免一次
校验把大文件拉进内存；这是有意的性能取舍。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from ubismart.sandbox.fs import SandboxFsError, SandboxFsTooLarge
from ubismart.sandbox.pathguard import SandboxPathError

# 单次校验允许整文件读入的上限；超过后退化为“只查行号非负”。
MAX_CITE_BYTES = 4_000_000
# 校验结果按路径缓存，避免同一文件被多条引用反复读。
_CACHE_LIMIT = 64
# 只缓存不超过该字节数的文件词元；更大文件每次校验都重新读，控制内存。
_CACHE_TEXT_BYTES = 512_000
_CODE_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")
_STOPWORDS = frozenset(
    {
        "this", "that", "with", "from", "have", "will", "should",
        "code", "file", "line", "test", "main", "true", "false",
        "return", "class", "import", "function", "entry", "uses",
        "used", "about", "into", "when", "where", "which", "there",
        "here", "note", "source", "supports", "calls", "defined",
    }
)

CitationValidator = Callable[[str, int, str], bool]


def _text_tokens(text: str) -> set[str]:
    """把文件正文里的代码型标识符压成小写集合，供 note 内容匹配。"""
    return {token.lower() for token in _CODE_TOKEN_RE.findall(str(text or ""))}


def _evidence_tokens(snippet: str) -> set[str]:
    """从 note 中提取“代码型”标识符，作为内容匹配的弱证据。

    普通英文单词噪音太大，只保留带下划线、驼峰或较长的标识符；
    纯中文 note 不产生 token，此时只做行号与空行校验。
    """
    tokens: set[str] = set()
    for raw in _CODE_TOKEN_RE.findall(str(snippet or "")):
        lowered = raw.lower()
        if lowered in _STOPWORDS:
            continue
        if "_" in raw or any(char.isupper() for char in raw[1:]) or len(raw) >= 6:
            tokens.add(lowered)
    return tokens


_FileFacts = tuple[bool, int, set[int], set[str]]


def _facts_from_text(text: str) -> _FileFacts:
    """把正文压成“大文件标记 / 行数 / 非空行 / 代码词元”。"""
    lines = text.splitlines()
    nonblank = {
        index + 1 for index, item in enumerate(lines) if item.strip()
    }
    return False, len(lines), nonblank, _text_tokens(text)


def _load_facts(
    fs: Any,
    lexical: str,
    info: Any,
    cache: dict[str, _FileFacts],
) -> _FileFacts | None:
    """读取或复用缓存的文件校验事实；读取失败返回 None。"""
    cached = cache.get(lexical)
    if cached is not None:
        return cached
    if int(getattr(info, "size", 0) or 0) > MAX_CITE_BYTES:
        facts: _FileFacts = (True, 0, set(), set())
        cache[lexical] = facts
        return facts
    try:
        text = fs.read_text(lexical, max_bytes=MAX_CITE_BYTES)
    except SandboxFsTooLarge:
        facts = (True, 0, set(), set())
        cache[lexical] = facts
        return facts
    except (SandboxFsError, SandboxPathError):
        return None
    facts = _facts_from_text(text)
    # 大文件只缓存压缩后的行号/词元，过大的正文干脆不缓存，避免校验本身
    # 把几十 MB 文本留在内存里。
    if len(text) <= _CACHE_TEXT_BYTES:
        if len(cache) >= _CACHE_LIMIT:
            cache.clear()
        cache[lexical] = facts
    return facts


def make_citation_validator(fs: Any) -> CitationValidator:
    """基于只读文件系统构造引用校验器。

    参数:
        fs: 需要提供 `probe(path)` 与 `read_text(path, max_bytes=...)`，
            通常是 `SandboxFs`。

    返回:
        `(path, line, snippet="") -> bool`；任何探测/读取失败都按无效引用处理。
    """
    cache: dict[str, _FileFacts] = {}

    def validate(path: str, line: int, snippet: str = "") -> bool:
        """校验一条引用是否可信；`snippet` 为 note 或结论原文。"""
        try:
            lexical, info = fs.probe(str(path))
        except (SandboxFsError, SandboxPathError):
            return False
        if not (info.exists and info.is_file):
            return False
        try:
            number = int(line)
        except (TypeError, ValueError):
            return False
        if number < 1:
            # line=0 表示“未定位”，只能算路径级线索，不能算已验证的行引用。
            return False
        facts = _load_facts(fs, lexical, info, cache)
        if facts is None:
            return False
        too_large, line_count, nonblank, file_tokens = facts
        if too_large:
            # 大文件不整读；行号范围无法廉价验证，只保留“非负”这一层。
            return True
        if number > line_count or number not in nonblank:
            return False
        evidence = _evidence_tokens(snippet)
        return not evidence or bool(evidence & file_tokens)

    return validate
