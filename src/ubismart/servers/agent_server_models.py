"""A3 Agent Server HTTP 请求模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class RunBody(BaseModel):
    """`POST /v1/runs` 请求体：用户提示词与目标会话。"""

    prompt: str = Field(min_length=1, max_length=200_000)
    thread_id: str = Field(min_length=1, max_length=64)


class ResumeBody(BaseModel):
    """`POST /v1/resume/{thread}` 请求体：call_id → 是否批准。"""

    decisions: dict[str, bool] = Field(default_factory=dict)


class SteerBody(BaseModel):
    """`POST /v1/steer/{thread}` 请求体：运行中干预动作。"""

    action: str = "cancel"
    text: str = ""
    role: str = "explore"


class RestoreBody(BaseModel):
    """`POST /v1/restore` 请求体：按路径/快照 id/前缀回滚文件内容。"""

    thread_id: str
    path: str = ""
    snapshot_id: str = ""
    prefix: str = ""
    dry_run: bool = False


class MemoryBody(BaseModel):
    """`POST /v1/memory` 请求体：长期记忆的新增/删除/置顶/调优先级。"""

    action: Literal["remember", "forget", "clear", "pin", "priority"]
    text: str = ""
    index: int = -1
    scope: str = "project"
    pinned: bool = True
    priority: int = 0
    thread_id: str = ""


class DeleteUploadBody(BaseModel):
    """`DELETE /v1/uploads/{thread}` 请求体：待删除的上传相对路径。"""

    path: str


class CompactBody(BaseModel):
    """`POST /v1/compact/{thread}` 请求体：压缩时保留的最近轮次数。"""

    keep_recent: int = 6


class WorkspaceImportBody(BaseModel):
    """把宿主目录导入到 context.workspace（RFC-0001）。"""

    source_path: str = Field(min_length=1, max_length=4096)
    mode: Literal["copy"] = "copy"
    quota_bytes: int = Field(default=0, ge=0)
    max_files: int = Field(default=200_000, ge=1)
    max_bytes: int = Field(default=0, ge=0)


class WorkspaceRollbackBody(BaseModel):
    """回滚到指定 revision/git 提交的请求体。"""
    revision_id: str = Field(min_length=1, max_length=36)
    git_commit: str = Field(min_length=7, max_length=64)


class WorkspaceArchiveDeleteBody(BaseModel):
    """删除指定归档的请求体。"""
    archive_path: str = Field(min_length=1, max_length=4096)


class WorkspaceRestoreBody(BaseModel):
    """从归档恢复工作区的请求体。"""
    revision_id: str = Field(min_length=1, max_length=36)
    archive_path: str = Field(min_length=1, max_length=4096)
    archive_sha256: str = ""
    git_commit: str = ""
