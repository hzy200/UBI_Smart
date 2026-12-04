"""审计子系统：可追溯的事实源。

不变量：
- **由 runtime 写**：审计只在宿主侧由 runtime 调用 `AuditLogger.write` 落盘，
  前端/模型都无法绕过或伪造；沙箱内命令也改不到宿主侧的审计目录。
- **失败即报错**：写失败抛 `AuditError`，由 runtime 转成 `RunFailed`，
  绝不静默丢弃或降级成普通日志。
- **可验证**：记录带哈希链，`verify_audit_files` 能检出断链与内容篡改。

对外只暴露 logger 与记录模型，调用方不需要关心分片、哈希与读取细节。
"""

from ubismart.audit.logger import (
    AuditError,
    AuditLogger,
    audit_files_by_day,
    read_records,
    read_records_many,
    verify_audit_files,
)
from ubismart.audit.models import AuditRecord

__all__ = [
    "AuditError",
    "AuditLogger",
    "AuditRecord",
    "audit_files_by_day",
    "read_records",
    "read_records_many",
    "verify_audit_files",
]
