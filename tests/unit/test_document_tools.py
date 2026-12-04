"""document_read / 二进制解析。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ubismart.config import Settings
from ubismart.tools.artifacts import unpack
from ubismart.tools.documents import build_document_tools
from ubismart.tools.documents.extract import parse_document
from ubismart.tools.documents.models import (
    DocumentError,
    DocumentLimits,
    UnsupportedFormat,
)
from ubismart.tools.documents.tool import cleanup_document_cache


def _settings() -> Settings:
    """构造忽略 .env 的默认 Settings。"""
    return Settings(_env_file=None)


def _tool(root: Path):
    """构造 document_read 工具（build_document_tools 的第一个）。"""
    return build_document_tools(_settings(), root=str(root))[0]


def _invoke(tool, **kwargs) -> tuple[str, dict]:
    """调用工具并拆包，返回 (文本, artifact) 且断言 artifact 存在。"""
    raw = tool.invoke(kwargs)
    text, artifact = unpack(raw)
    assert artifact is not None
    return text, artifact


def test_markdown_returns_heading_anchors(tmp_path: Path) -> None:
    """Markdown 按标题层级输出 heading 锚点，供下游引用与切片定位。"""
    (tmp_path / "a.md").write_text("# 标题\n\n正文\n\n## 小节\n\n内容", encoding="utf-8")
    text, artifact = _invoke(
        _tool(tmp_path), path="a.md", reason="test", mode="auto"
    )
    assert artifact["ok"] is True
    assert artifact["kind"] == "document"
    assert "[heading=1]" in text
    assert "[heading=2]" in text


def test_docx_paragraphs_and_tables(tmp_path: Path) -> None:
    """docx 段落与表格分别带 paragraph/table 锚点，表格渲染成「A | B」文本。"""
    from docx import Document

    document = Document()
    document.add_heading("标题", level=1)
    document.add_paragraph("正文")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "A"
    table.cell(0, 1).text = "B"
    path = tmp_path / "a.docx"
    document.save(path)

    model = parse_document(str(path), path.read_bytes(), limits=DocumentLimits())
    anchors = [block.anchor for block in model.blocks]
    assert "paragraph=1" in anchors
    assert "table=1" in anchors
    text, artifact = _invoke(
        _tool(tmp_path), path="a.docx", reason="test", mode="auto"
    )
    assert artifact["ok"] is True
    assert "A | B" in text


def test_docx_headers_footers_and_notes(tmp_path: Path) -> None:
    """页眉/页脚/批注/脚注都被解析为对应 kind，文本一并进入输出。"""
    import io
    import zipfile

    from docx import Document

    document = Document()
    document.add_paragraph("body")
    document.sections[0].header.paragraphs[0].text = "页眉内容"
    document.sections[0].footer.paragraphs[0].text = "页脚内容"
    path = tmp_path / "extras.docx"
    document.save(path)

    # 注入 comments.xml / footnotes.xml，模拟真实批注与脚注。
    source = path.read_bytes()
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(source)) as original:
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as target:
            for info in original.infolist():
                target.writestr(info, original.read(info))
            target.writestr(
                "word/comments.xml",
                '<?xml version="1.0"?>'
                '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:comment w:id="1" w:author="审阅人"><w:p><w:r>'
                '<w:t>这是一条批注</w:t></w:r></w:p></w:comment></w:comments>',
            )
            target.writestr(
                "word/footnotes.xml",
                '<?xml version="1.0"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:footnote w:id="1"><w:p><w:r>'
                '<w:t>这是一条脚注</w:t></w:r></w:p></w:footnote></w:footnotes>',
            )
    path.write_bytes(buffer.getvalue())

    model = parse_document("extras.docx", path.read_bytes(), limits=DocumentLimits())
    kinds = {block.kind for block in model.blocks}
    text = "\n".join(block.text for block in model.blocks)
    assert {"header", "footer", "section"} <= kinds
    assert "页眉内容" in text and "页脚内容" in text
    assert "这是一条批注" in text and "这是一条脚注" in text


def test_xlsx_sheet_anchor(tmp_path: Path) -> None:
    """xlsx 的表格模式带 sheet=<名>! 锚点，并正确渲染单元格。"""
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "数据"
    sheet["A1"] = "名称"
    sheet["B1"] = "数量"
    sheet["A2"] = "苹果"
    sheet["B2"] = 3
    path = tmp_path / "a.xlsx"
    workbook.save(path)

    text, artifact = _invoke(
        _tool(tmp_path), path="a.xlsx", reason="test", mode="tables"
    )
    assert artifact["ok"] is True
    assert "sheet=数据!" in text
    assert "苹果 | 3" in text


def test_pptx_slide_and_notes(tmp_path: Path) -> None:
    """outline 模式按页输出 slide 锚点，标题文本出现在结果中。"""
    from pptx import Presentation

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    slide.shapes.title.text = "第一页"
    slide.notes_slide.notes_text_frame.text = "备注"
    path = tmp_path / "a.pptx"
    presentation.save(path)

    text, artifact = _invoke(
        _tool(tmp_path), path="a.pptx", reason="test", mode="outline"
    )
    assert artifact["ok"] is True
    assert "[slide=1]" in text
    assert "第一页" in text


def test_pdf_page_anchor(tmp_path: Path) -> None:
    """PDF 文本层按页输出 page 锚点，提取到的文字可检索。"""
    from reportlab.pdfgen import canvas

    path = tmp_path / "a.pdf"
    pdf = canvas.Canvas(str(path))
    pdf.drawString(72, 720, "hello pdf")
    pdf.showPage()
    pdf.save()

    text, artifact = _invoke(
        _tool(tmp_path), path="a.pdf", reason="test", mode="auto"
    )
    assert artifact["ok"] is True
    assert "page=1" in text
    assert "hello pdf" in text


def test_docx_and_pptx_embedded_images(tmp_path: Path) -> None:
    """include_images 时把内嵌图片导出为文件，并在文本里给出 image_inspect 提示。"""
    from docx import Document
    from docx.shared import Inches
    from PIL import Image
    from pptx import Presentation

    icon = tmp_path / "icon.png"
    Image.new("RGB", (16, 16), (255, 0, 0)).save(icon)

    docx = Document()
    docx.add_paragraph("正文")
    docx.add_picture(str(icon), width=Inches(1))
    docx.save(tmp_path / "with-image.docx")

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    slide.shapes.add_picture(str(icon), Inches(1), Inches(1))
    presentation.save(tmp_path / "with-image.pptx")

    tools = {
        tool.name: tool
        for tool in build_document_tools(_settings(), root=str(tmp_path))
    }
    for name in ("with-image.docx", "with-image.pptx"):
        text, artifact = unpack(
            tools["document_read"].invoke(
                {
                    "path": name,
                    "reason": "test",
                    "mode": "auto",
                    "include_images": True,
                }
            )
        )
        assert artifact and artifact["ok"] is True, text
        assert artifact["image_paths"], name
        image_path = artifact["image_paths"][0]
        assert (tmp_path / image_path).is_file()
        assert "image_inspect" in text


def test_pdf_metadata_and_text_layer_quality(tmp_path: Path) -> None:
    """PDF 元数据（标题/作者）被读出，且逐页字符数反映文本层质量、无需 OCR。"""
    from reportlab.pdfgen import canvas

    path = tmp_path / "meta.pdf"
    pdf = canvas.Canvas(str(path))
    pdf.setTitle("测试标题")
    pdf.setAuthor("作者")
    pdf.drawString(72, 720, "hello")
    pdf.showPage()
    pdf.drawString(72, 720, "second page")
    pdf.showPage()
    pdf.save()
    model = parse_document(str(path), path.read_bytes(), limits=DocumentLimits())
    assert model.metadata["title"] == "测试标题"
    assert model.metadata["author"] == "作者"
    assert model.page_chars[0] >= 5
    assert model.page_chars[1] >= 11
    assert model.scanned_pages == []
    assert model.needs_ocr is False


def test_scanned_pdf_is_skipped_by_default_text_only_mode(tmp_path: Path) -> None:
    """无文本层的页面被识别为扫描页并提示 needs_ocr，默认只处理文本型。"""
    from reportlab.pdfgen import canvas

    path = tmp_path / "scan.pdf"
    pdf = canvas.Canvas(str(path))
    pdf.showPage()
    pdf.save()
    model = parse_document(str(path), path.read_bytes(), limits=DocumentLimits())
    assert model.scanned_pages == [1]
    assert model.needs_ocr is True
    assert any("仅处理文本型" in warning for warning in model.warnings)


def test_pdf_tables_are_extracted_from_text_layer(tmp_path: Path) -> None:
    """带表线的 PDF 表格被识别为 table block，锚点为 page=1/table=1，单元格内容保留。"""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

    path = tmp_path / "table.pdf"
    document = SimpleDocTemplate(str(path), pagesize=A4)
    table = Table([["Name", "Qty"], ["Apple", "3"]])
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 1, colors.black),
    ]))
    document.build([table])
    model = parse_document(str(path), path.read_bytes(), limits=DocumentLimits())
    anchors = [block.anchor for block in model.blocks if block.kind == "table"]
    assert "page=1/table=1" in anchors
    assert any(
        "Apple" in cell
        for block in model.blocks
        if block.kind == "table"
        for row in block.rows
        for cell in row
    )


class _FakeCacheFs:
    """记录删除路径的假缓存文件系统。"""
    def __init__(self) -> None:
        """初始化删除记录。"""
        self.removed: list[str] = []

    def lexical(self, path: str) -> str:
        """返回原样路径。"""
        return path

    def list_dir(self, path: str, *, max_depth: int = 1, limit: int = 200):
        """按目录返回预置条目列表。"""
        if path.endswith(".agent/documents"):
            return [("d", "old"), ("d", "new")]
        return [("f", "extract.json")]

    def stat(self, path: str):
        """返回带大小的 stat，新路径 mtime 更大。"""
        class _Info:
            """带 size/mtime 的最小 stat 结构。"""
            size = 10
            mtime = 1.0 if "old" in path else 9_999_999_999.0

        return _Info()

    def remove(self, path: str) -> bool:
        """记录删除路径并返回成功。"""
        self.removed.append(path)
        return True


def test_document_cache_capacity_cleanup_removes_oldest() -> None:
    """缓存超容量时按最旧优先清理（max_bytes 触发），返回删除数量。"""
    fs = _FakeCacheFs()
    removed = cleanup_document_cache(fs, max_bytes=10, ttl_days=0)
    assert removed == 1
    assert any("old" in path for path in fs.removed)


def test_document_cache_ttl_cleanup() -> None:
    """过期缓存（ttl_days 内未访问）会被清理。"""
    fs = _FakeCacheFs()
    removed = cleanup_document_cache(fs, max_bytes=0, ttl_days=1)
    assert removed >= 1
    assert any("old" in path for path in fs.removed)


def test_pdf_attachments_are_extracted_and_parsed(tmp_path: Path) -> None:
    """PDF 附件被解包并逐级解析：纯文本与嵌套 docx 的正文都进入结果。"""
    import io

    from docx import Document
    from pypdf import PdfWriter

    nested = Document()
    nested.add_paragraph("nested attachment text")
    nested_buffer = io.BytesIO()
    nested.save(nested_buffer)

    path = tmp_path / "with-attachment.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_attachment("note.txt", b"hello attachment")
    writer.add_attachment("nested.docx", nested_buffer.getvalue())
    with path.open("wb") as handle:
        writer.write(handle)

    tools = {
        tool.name: tool
        for tool in build_document_tools(_settings(), root=str(tmp_path))
    }
    text, artifact = unpack(
        tools["document_read"].invoke(
            {
                "path": "with-attachment.pdf",
                "reason": "test",
                "mode": "auto",
                "include_attachments": True,
            }
        )
    )
    assert artifact and artifact["ok"] is True, text
    assert artifact["attachments"] == 2
    assert "hello attachment" in text
    assert "nested attachment text" in text
    assert any(
        block.kind == "attachment"
        for block in parse_document(
            "with-attachment.pdf",
            path.read_bytes(),
            limits=DocumentLimits(),
        ).blocks
    )


def test_pptx_layout_svg_contains_text_and_image(tmp_path: Path) -> None:
    """开启版式渲染时生成 SVG，既含标题文字也含图片引用节点。"""
    from PIL import Image
    from pptx import Presentation
    from pptx.util import Inches

    icon = tmp_path / "icon.png"
    Image.new("RGB", (8, 8), (0, 0, 255)).save(icon)
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    slide.shapes.title.text = "版式标题"
    slide.shapes.add_picture(str(icon), Inches(1), Inches(1))
    path = tmp_path / "layout.pptx"
    presentation.save(path)

    model = parse_document(
        "layout.pptx",
        path.read_bytes(),
        limits=DocumentLimits(pptx_layout=True, pptx_layout_images=True),
    )
    assert model.slide_layouts
    svg = model.slide_layouts[0]["svg"]
    assert "版式标题" in svg
    assert "<image" in svg


def test_pdf_page_image_renders_png(tmp_path: Path) -> None:
    """pdf_page_image 把指定页渲染成 PNG，落盘在 .agent/documents 下且带 PNG 头。"""
    from reportlab.pdfgen import canvas

    path = tmp_path / "a.pdf"
    pdf = canvas.Canvas(str(path))
    pdf.drawString(72, 720, "hello")
    pdf.showPage()
    pdf.save()
    tools = {
        tool.name: tool
        for tool in build_document_tools(_settings(), root=str(tmp_path))
    }
    text, artifact = unpack(
        tools["pdf_page_image"].invoke(
            {"path": "a.pdf", "page": 1, "reason": "test"}
        )
    )
    assert artifact and artifact["ok"] is True, text
    image_path = artifact["image_path"]
    assert image_path.startswith(".agent/documents/")
    assert (tmp_path / image_path).is_file()
    assert (tmp_path / image_path).read_bytes().startswith(b"\x89PNG")


def test_legacy_formats_are_rejected_with_actionable_hint(tmp_path: Path) -> None:
    """旧版 .doc 等格式被拒，异常与工具结果都给出「改用 docx/pptx」的可操作提示。"""
    path = tmp_path / "a.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0legacy")
    with pytest.raises(UnsupportedFormat) as exc:
        parse_document(str(path), path.read_bytes())
    assert "docx/pptx" in str(exc.value)
    text, artifact = _invoke(
        _tool(tmp_path), path="a.doc", reason="test", mode="auto"
    )
    assert artifact["ok"] is False
    assert "docx/pptx" in text


def test_disk_cache_is_written_and_reused(tmp_path: Path) -> None:
    """解析结果落到 .agent/documents/<sha>/extract.json，二次读取命中缓存。"""
    content = "# 缓存测试\n\n唯一内容 cache-42\n"
    (tmp_path / "cache.md").write_text(content, encoding="utf-8")
    tool = _tool(tmp_path)
    first_text, first = _invoke(
        tool, path="cache.md", reason="test", mode="auto"
    )
    assert first["ok"] is True
    cache_files = list(
        (tmp_path / ".agent" / "documents").glob("*/extract.json")
    )
    assert cache_files, "expected .agent/documents/<sha>/extract.json"
    second_text, second = _invoke(
        tool, path="cache.md", reason="test", mode="auto"
    )
    assert second["sha256"] == first["sha256"]
    assert second["cached"] is True
    assert "唯一内容" in first_text and "唯一内容" in second_text


def test_zip_bomb_is_rejected(tmp_path: Path) -> None:
    """高压缩比的 zip 炸弹在解压前被拒（压缩比/体积超限）。"""
    import zipfile

    path = tmp_path / "bomb.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "0" * (5 * 1024 * 1024))
    with pytest.raises(Exception) as exc:
        parse_document(str(path), path.read_bytes(), limits=DocumentLimits())
    assert "压缩比" in str(exc.value) or "过大" in str(exc.value)


def test_macro_and_ole_files_are_rejected(tmp_path: Path) -> None:
    """启用宏的 docm 与旧版 OLE(xls) 都被拒绝，避免触发宏或解析器漏洞。"""
    macro = tmp_path / "macro.docm"
    macro.write_bytes(b"PK\x03\x04macro")
    with pytest.raises(UnsupportedFormat):
        parse_document(str(macro), macro.read_bytes())
    ole = tmp_path / "legacy.xls"
    ole.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1legacy")
    with pytest.raises(DocumentError):
        parse_document(str(ole), ole.read_bytes())


def test_pdf_javascript_is_not_executed(tmp_path: Path) -> None:
    """PDF 内嵌 JS 不会被解析器执行；空白页仍按扫描页处理。"""
    from pypdf import PdfWriter

    path = tmp_path / "js.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    # pypdf 7 移除了 add_js；6.15 还没有 add_open_action，按能力分支。
    if hasattr(writer, "add_open_action"):
        from pypdf.actions import JavaScript

        writer.add_open_action(JavaScript("app.alert('should not run');"))
    else:
        writer.add_js("app.alert('should not run');")
    with path.open("wb") as handle:
        writer.write(handle)
    model = parse_document(str(path), path.read_bytes(), limits=DocumentLimits())
    assert model.pages == 1
    assert model.scanned_pages == [1]


def test_nested_zip_entry_is_not_extracted(tmp_path: Path) -> None:
    """包内的嵌套 zip 不会被递归解压，防止绕过体积/压缩比限制。"""
    import io
    import zipfile

    from docx import Document

    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("secret.txt", "nested payload")
    base = tmp_path / "base.docx"
    document = Document()
    document.add_paragraph("body")
    document.save(base)
    path = tmp_path / "nested.docx"
    with zipfile.ZipFile(base) as original:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
            for info in original.infolist():
                target.writestr(info, original.read(info))
            target.writestr("word/embedded.zip", inner.getvalue())
    model = parse_document(str(path), path.read_bytes(), limits=DocumentLimits())
    assert "nested payload" not in "\n".join(
        block.text for block in model.blocks
    )


def test_oversized_xml_part_is_rejected(tmp_path: Path) -> None:
    """单个 XML 部件超过上限时报「XML 部分过大」，不进入解析。"""
    import zipfile

    path = tmp_path / "big-xml.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<a>" + "x" * 5000 + "</a>")
    limits = DocumentLimits(max_xml_part_bytes=1000, max_zip_ratio=10_000)
    with pytest.raises(Exception) as exc:
        parse_document(str(path), path.read_bytes(), limits=limits)
    assert "XML 部分过大" in str(exc.value)


def test_xxe_document_is_rejected(tmp_path: Path) -> None:
    """带外部实体（XXE）的文档被拒绝，解析器不会读取本地文件。"""
    import zipfile

    path = tmp_path / "xxe.docx"
    malicious = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        "<foo>&xxe;</foo>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", malicious)
    with pytest.raises(Exception) as exc:
        parse_document(str(path), path.read_bytes(), limits=DocumentLimits())
    assert "XML" in str(exc.value)


def test_secret_file_is_rejected(tmp_path: Path) -> None:
    """敏感文件（如 .env）被读保护拦截，返回 rejected 而非泄露内容。"""
    (tmp_path / ".env").write_text("TOKEN=secret", encoding="utf-8")
    text, artifact = _invoke(
        _tool(tmp_path), path=".env", reason="test", mode="auto"
    )
    assert artifact["rejected"] is True
    assert "读保护" in text


def test_invalid_json_payload_not_confused_with_artifact(tmp_path: Path) -> None:
    """文件内容是像 artifact 的 JSON 文本时，仍按 txt 解析，不误当作结构化产物。"""
    (tmp_path / "a.txt").write_text('{"text": "x"}', encoding="utf-8")
    text, artifact = _invoke(
        _tool(tmp_path), path="a.txt", reason="test", mode="auto"
    )
    assert artifact["ok"] is True
    assert json.loads(json.dumps(artifact))["format"] == "txt"
