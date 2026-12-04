"""Web 入参校验。"""

from __future__ import annotations

import re
import uuid

from fastapi import HTTPException

_THREAD_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def check_thread_id(thread_id: str) -> str:
    """校验并规范化会话 thread_id。

    thread_id 会参与文件路径、审计索引与 runtime 注册表键，因此只允许
    字母/数字/下划线/连字符（正则见 `_THREAD_RE`），防止路径穿越或注入。
    空值视为“未指定”，生成 12 位随机 id 供新建会话使用。

    参数:
        thread_id: 客户端提供的原始 id（可为空）。
    返回:
        合法的 thread_id，或新生成的随机 id。
    异常:
        HTTPException(422): 非空但格式非法。
    """
    text = str(thread_id or "").strip()
    if not text:
        return uuid.uuid4().hex[:12]
    if not _THREAD_RE.match(text):
        raise HTTPException(
            status_code=422,
            detail="thread_id 只允许字母、数字、下划线、连字符，长度 1–64",
        )
    return text
