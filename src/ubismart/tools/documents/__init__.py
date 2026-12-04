"""文档解析与受限编辑能力。

对外聚合三块：
- `extract`：把二进制/文本文档解析成带锚点的 `DocumentModel`（只读字节，
  依赖按需导入，绝不执行宏或外部转换进程）；
- `edit`：DOCX/XLSX/PPTX 的内存内编辑，输出到**新路径**，拒绝宏文档与跨格式；
- `tool`：把上述能力包装成 `document_read` / `pdf_page_image` / `document_edit`
  工具，负责路径校验、只读/写入策略与缓存。

这里只做再导出，具体契约与限制见各子模块 docstring。
"""

from ubismart.tools.documents.edit import (
    DOCUMENT_EDIT,
    DocumentEditInput,
    DocumentEditOperation,
    apply_edits,
)
from ubismart.tools.documents.extract import (
    extract_embedded_images,
    extract_pdf_attachments,
    parse_document,
)
from ubismart.tools.documents.models import (
    DocumentBlock,
    DocumentError,
    DocumentLimits,
    DocumentModel,
    DocumentTooLarge,
    UnsupportedFormat,
)
from ubismart.tools.documents.tool import (
    DOCUMENT_READ,
    PDF_PAGE_IMAGE,
    build_document_tools,
)

__all__ = [
    "DOCUMENT_EDIT",
    "DOCUMENT_READ",
    "PDF_PAGE_IMAGE",
    "DocumentBlock",
    "DocumentEditInput",
    "DocumentEditOperation",
    "DocumentError",
    "DocumentLimits",
    "DocumentModel",
    "DocumentTooLarge",
    "UnsupportedFormat",
    "apply_edits",
    "build_document_tools",
    "extract_embedded_images",
    "extract_pdf_attachments",
    "parse_document",
]
