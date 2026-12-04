"""每用户跨工作区的资料库（Phase 1）。

只存用户主动上传的参考资料，不索引 workspace 文件。正文与索引放在
library_root 下，由 A4 的 `SandboxFs` 读写；A2 只做认证、配额与代理。

这里是库的公共门面：重导出数据模型、错误类型、根目录解析与 `LibraryStore`。
调用方（runtime/tools/web 路由）应通过本包导入，避免直接依赖内部模块路径。
每个 `LibraryStore` 只绑定一个用户的根目录，跨用户访问必须在更上层拒绝。
"""

from ubismart.library.models import (
    Chunk,
    LibraryError,
    LibraryNotFound,
    LibraryQuotaExceeded,
    LibraryTooLarge,
    SupportedFormatError,
)
from ubismart.library.root import ensure_library_root, resolve_library_root
from ubismart.library.store import LibraryStore

__all__ = [
    "Chunk",
    "LibraryError",
    "LibraryNotFound",
    "LibraryQuotaExceeded",
    "LibraryStore",
    "LibraryTooLarge",
    "SupportedFormatError",
    "ensure_library_root",
    "resolve_library_root",
]
