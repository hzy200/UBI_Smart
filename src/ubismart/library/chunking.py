"""把 `DocumentModel` 切成带锚点的稳定 chunk。

切块必须保留来源坐标：PDF 的页、DOCX 的段落/标题、XLSX 的 sheet 与行范围。
模型看到的是片段，不是整篇；`anchor` 是后续引用与回溯的唯一坐标。
"""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, Any

from ubismart.library.models import Chunk

if TYPE_CHECKING:
    from ubismart.tools.documents.models import DocumentBlock, DocumentModel

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


def _heading_level(block: DocumentBlock) -> int:
    """推断标题层级：优先 block 元数据，否则解析 Markdown 的 `#` 数量。"""
    raw = block.meta.get("level") if isinstance(block.meta, dict) else None
    try:
        level = int(raw or 0)
    except (TypeError, ValueError):
        level = 0
    if level > 0:
        return min(level, 6)
    match = _HEADING_RE.match(str(block.text or ""))
    return len(match.group(1)) if match else 0


_SENTENCE_RE = re.compile(r"(?<=[。！？!?；;])")


def _hard_split(text: str, limit: int, overlap: int) -> list[str]:
    """最后兜底：按字符窗口切，块间保留少量重叠。

    单句/无段落分隔的超长文本只能按长度切；优先在窗口后段找换行，避免把
    行内内容从中间截断。`overlap` 防止上下文在块边界处完全丢失。
    """
    parts: list[str] = []
    start = 0
    length = len(text)
    while start < length:
        end = min(length, start + limit)
        if end < length:
            floor = start + int(limit * 0.6)
            cut = text.rfind("\n", floor, end)
            if cut > start:
                end = cut
        part = text[start:end].strip()
        if part:
            parts.append(part)
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return parts


def _split_long_paragraph(text: str, limit: int, overlap: int) -> list[str]:
    """长段落优先按句号/问号等句末标点切开；单句过长再硬切。

    按句子重组可让每个 chunk 尽量语义完整；中文句号、英文句点与分号都算
    边界，避免只按字符切断。
    """
    sentences = [part for part in _SENTENCE_RE.split(text) if part.strip()]
    if len(sentences) <= 1:
        return _hard_split(text, limit, overlap)
    parts: list[str] = []
    current = ""
    for sentence in sentences:
        candidate = f"{current}{sentence}"
        if current and len(candidate) > limit:
            parts.append(current.strip())
            current = sentence
        else:
            current = candidate
        if len(current) > limit:
            parts.extend(_hard_split(current, limit, overlap))
            current = ""
    if current.strip():
        parts.append(current.strip())
    return parts


def _split_text(text: str, limit: int, overlap: int) -> list[str]:
    """按段落/句子切分，最后才按字符兜底。

    `limit` 下限 200 字符，避免过小的配置产生大量碎片；`overlap` 不超过块
    长的三分之一，防止重叠大于步进导致死循环。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    limit = max(200, int(limit))
    overlap = max(0, min(int(overlap), limit // 3))
    if len(raw) <= limit:
        return [raw]

    paragraphs = [
        part.strip() for part in re.split(r"\n\s*\n", raw) if part.strip()
    ]
    parts: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if len(paragraph) > limit:
            if current:
                parts.append(current.strip())
                current = ""
            parts.extend(_split_long_paragraph(paragraph, limit, overlap))
            continue
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) > limit:
            if current:
                parts.append(current.strip())
            current = paragraph
        else:
            current = candidate
    if current.strip():
        parts.append(current.strip())
    return parts or _hard_split(raw, limit, overlap)


def _cell(value: Any) -> str:
    """把单元格规范成单行文本；制表符换成空格以保持 TSV 列结构。"""
    return str(value if value is not None else "").replace("\t", " ").strip()


def _table_text(header: list[str], rows: list[list[str]]) -> str:
    """把表头与行序列化成 TSV 文本，跳过全空行。"""
    lines: list[str] = []
    if header:
        lines.append("\t".join(header))
    lines.extend("\t".join(row) for row in rows)
    return "\n".join(line for line in lines if line.strip())


def _table_chunks(
    block: DocumentBlock,
    *,
    max_chars: int,
) -> list[tuple[str, str]]:
    """返回 `(text, anchor_suffix)`；表头在每块重复。

    `anchor_suffix` 形如 `;rows=a-b`，记录本块对应的数据行范围（从 1 开始），
    与 `block.anchor`（sheet 名等）拼成完整引用坐标。表头逐块重复，保证
    单独一条 chunk 也能理解列含义。
    """
    rows = [
        [_cell(value) for value in row]
        for row in (block.rows or [])
        if any(str(value).strip() for value in row)
    ]
    if not rows:
        text = str(block.text or "").strip()
        return [(text, "")] if text else []

    header = rows[0]
    body = rows[1:]
    if not body:
        return [(_table_text(header, []), "")]

    chunks: list[tuple[str, str]] = []
    start = 0
    while start < len(body):
        end = start
        while end < len(body):
            candidate = _table_text(header, body[start : end + 1])
            if end > start and len(candidate) > max_chars:
                break
            end += 1
        group = _table_text(header, body[start:end])
        if group:
            suffix = f";rows={start + 1}-{end}"
            chunks.append((group, suffix))
        start = max(end, start + 1)
    return chunks


def _prefix_heading(text: str, heading: str) -> str:
    """把当前标题链前缀到正文，让片段脱离原文后仍可定位上下文。

    若正文首行已是同一标题则不重复，避免标题行被叠加多次。
    """
    if not heading:
        return text
    first = text.lstrip().splitlines()[0] if text.strip() else ""
    if first.strip() == heading:
        return text
    return f"{heading}\n{text}"


def chunk_document(
    model: DocumentModel,
    *,
    item_id: str = "",
    max_chars: int = 4_000,
    overlap: int = 200,
    max_chunks: int = 20_000,
) -> tuple[list[Chunk], list[dict[str, Any]]]:
    """把 `DocumentModel` 切成带 anchor 的 chunk，并返回标题大纲。

    参数：
        model: `tools.documents` 的解析结果，块类型含 heading/text/table/sheet/
            slide/section；未知类型按正文处理。
        item_id: 条目 id，参与 `chunk_id` 哈希，跨条目隔离。
        max_chars: 单块字符上限；表格按行装箱，正文按段落/句子切。
        overlap: 正文兜底切分时的块间重叠字符数。
        max_chunks: 单条目 chunk 数上限，超出后静默停止，防止异常文档撑爆索引。

    返回：
        `(chunks, outline)`。`outline` 为 `{text, anchor, level}` 列表，供
        详情页展示；`chunks` 的 `anchor` 保留源坐标（页/sheet/行），是检索
        引用与回溯的唯一依据。

    副作用：无；纯函数，不读写磁盘。
    """
    chunks: list[Chunk] = []
    outline: list[dict[str, Any]] = []
    heading_stack: list[tuple[int, str]] = []
    buffer: list[str] = []
    buffer_anchor = ""
    ordinal = 0

    def current_heading() -> str:
        """把标题栈拼成 `一级 > 二级 > …` 的展示链。"""
        return " > ".join(text for _, text in heading_stack if text)

    def add(text: str, anchor: str, kind: str = "text") -> None:
        """切分一段正文并追加 chunk；块内按 `part=n` 区分锚点。"""
        nonlocal ordinal
        body = _prefix_heading(str(text or "").strip(), current_heading())
        if not body:
            return
        parts = _split_text(body, max_chars, overlap)
        for index, part in enumerate(parts, 1):
            if len(chunks) >= max_chunks:
                return
            part_anchor = anchor
            if len(parts) > 1:
                # 同一源锚点被切成多块时，用 part 序号保证引用可唯一定位。
                part_anchor = f"{anchor};part={index}" if anchor else f"part={index}"
            # 以条目+锚点+序号+正文前缀做稳定哈希，重建时 chunk_id 可复现。
            digest = hashlib.sha256(
                f"{item_id}:{part_anchor}:{ordinal}:{part[:64]}".encode()
            ).hexdigest()[:16]
            chunks.append(
                Chunk(
                    chunk_id=digest,
                    text=part,
                    anchor=part_anchor,
                    heading=current_heading(),
                    kind=kind,
                    ordinal=ordinal,
                )
            )
            ordinal += 1

    def flush() -> None:
        """把缓冲区里的连续正文块合并成 chunk 并清空缓冲。"""
        nonlocal buffer, buffer_anchor
        if not buffer:
            return
        add("\n\n".join(buffer), buffer_anchor)
        buffer = []
        buffer_anchor = ""

    for block in model.blocks or []:
        kind = str(block.kind or "text")
        if kind == "heading":
            flush()
            text = str(block.text or "").strip()
            if not text:
                continue
            level = _heading_level(block) or 1
            # 新标题截断到其层级之前，重建“父标题链”，保证上下文层级正确。
            heading_stack = heading_stack[: max(0, level - 1)]
            heading_stack.append((level, text))
            outline.append(
                {
                    "text": text,
                    "anchor": block.anchor,
                    "level": level,
                }
            )
            continue

        if kind == "slide":
            flush()
            text = str(block.text or "").strip()
            if text:
                add(text, block.anchor)
            continue

        if kind == "section":
            flush()
            text = str(block.text or "").strip()
            if text:
                heading_stack = [(1, text)]
                outline.append(
                    {"text": text, "anchor": block.anchor, "level": 1}
                )
            continue

        if kind in {"table", "sheet"} or (block.rows and kind != "text"):
            flush()
            for text, suffix in _table_chunks(
                block, max_chars=max_chars
            ):
                anchor = f"{block.anchor}{suffix}" if block.anchor else suffix
                if kind == "sheet" and block.text:
                    text = f"{block.text}\n{text}"
                add(text, anchor, kind="table")
            continue

        text = str(block.text or "").strip()
        if not text:
            continue
        if buffer and len("\n\n".join(buffer)) + len(text) + 2 > max_chars:
            flush()
        if not buffer:
            buffer_anchor = block.anchor
        buffer.append(text)
        if len(text) > max_chars:
            flush()

    flush()
    return chunks, outline
