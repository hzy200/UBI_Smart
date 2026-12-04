"""会话轨迹文件的读写。

轨迹是桌面/Web UI 的富文本对话（含工具卡片），与 checkpoint 的自然语言
历史分开存放。这里集中路径规则、清洗上限与分页，供 runs/sessions 路由复用。
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from ubismart.identity.tenancy import WebTenant

_LOG = logging.getLogger(__name__)

MAX_MESSAGES = 500
MAX_CHARS = 4_000_000


def transcript_path(tenant: WebTenant, public_thread: str) -> Path:
    """返回某会话轨迹文件的路径（租户审计目录下 `transcripts/`）。

    thread_id 先经 `tenant.thread_id` 加租户前缀，再去除不安全字符并截断，
    得到单段文件名，避免路径穿越与跨租户覆盖。
    """
    name = re.sub(
        r"[^A-Za-z0-9_.:-]+", "_", tenant.thread_id(public_thread)
    )[:120]
    return (
        Path(tenant.settings.resolved_audit_dir)
        / "transcripts"
        / f"{name or 'thread'}.json"
    )


def clean_transcript(raw: Any) -> list[dict[str, Any]]:
    """清洗客户端上报的轨迹：限制角色、长度与总量。

    前端轨迹属不可信输入：只接受已知 role，丢弃非字典项，逐字段截断，
    并在累计字符超过 `MAX_CHARS` 或条数超过 `MAX_MESSAGES` 时停止，
    防止超大请求体或内存膨胀。返回可安全落盘/回放的规范列表。

    异常:
        HTTPException(400): `raw` 不是数组。
    """
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="messages 必须是数组")
    cleaned: list[dict[str, Any]] = []
    total = 0
    for item in raw[:MAX_MESSAGES]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")[:16]
        if role not in {"user", "assistant", "system", "工具"}:
            continue
        text = str(item.get("text") or "")[:200_000]
        summary = str(item.get("summary") or "")[:20_000]
        preview = str(item.get("preview") or "")[:80_000]
        total += len(text) + len(summary) + len(preview) + 256
        if total > MAX_CHARS:
            break
        cleaned.append(
            {
                "role": role,
                "kind": str(item.get("kind") or "")[:16],
                "phase": str(item.get("phase") or "")[:16],
                "text": text,
                "summary": summary,
                "preview": preview,
                "name": str(item.get("name") or "")[:64],
                "level": str(item.get("level") or "")[:32],
                "state": str(item.get("state") or "")[:16],
                "call_id": str(item.get("call_id") or "")[:64],
                "duration_ms": item.get("duration_ms"),
                "exit_code": item.get("exit_code"),
                "ok": item.get("ok"),
            }
        )
    return cleaned


def _load_file(
    tenant: WebTenant,
    public_thread: str,
    *,
    limit: int | None = None,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], bool]:
    """从 JSON 轨迹文件分页读取（从最新往回）。

    返回 (消息切片, 是否还有更早的更); 文件缺失或损坏时返回空列表，
    不抛异常（轨迹是增强能力，不阻塞会话打开）。
    """
    path = transcript_path(tenant, public_thread)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], False
    if not isinstance(payload, dict):
        return [], False
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return [], False
    items = [item for item in messages if isinstance(item, dict)]
    if limit is None or limit <= 0:
        return items, False
    total = len(items)
    end = max(0, total - max(0, int(offset)))
    start = max(0, end - int(limit))
    return items[start:end], start > 0


def _save_file(
    tenant: WebTenant,
    public_thread: str,
    messages: list[dict[str, Any]],
) -> None:
    """原子写轨迹文件：先写临时文件再 `os.replace`，避免残留半截文件。"""
    path = transcript_path(tenant, public_thread)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(
        json.dumps(
            {"thread_id": public_thread, "messages": messages},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    os.replace(temp, path)


def load_transcript(
    tenant: WebTenant,
    public_thread: str,
    *,
    limit: int | None = None,
    offset: int = 0,
    control_store: Any | None = None,
    owner: str = "",
) -> tuple[list[dict[str, Any]], bool]:
    """按“从最新往回”分页读取；控制面可用时以 MySQL 为主。"""
    scope = str(owner or tenant.user)
    if control_store is not None:
        try:
            result = control_store.load_session_transcript(
                scope,
                public_thread,
                tenant=scope,
                limit=limit,
                offset=offset,
            )
            if result is not None:
                return result
        except Exception:  # noqa: BLE001 - DB 故障回退文件
            _LOG.warning("读取 MySQL 会话轨迹失败，回退文件", exc_info=True)
    items, has_more = _load_file(
        tenant, public_thread, limit=limit, offset=offset
    )
    if control_store is not None:
        # 旧 JSON 轨迹懒迁移到 MySQL；必须回填全文，不能只回填当前分页。
        full_items, _ = _load_file(tenant, public_thread)
        if full_items:
            try:
                control_store.save_session_transcript(
                    scope, public_thread, full_items, tenant=scope
                )
            except Exception:  # noqa: BLE001 - 迁移失败保留文件
                _LOG.warning("旧会话轨迹回填 MySQL 失败", exc_info=True)
    return items, has_more


def save_transcript(
    tenant: WebTenant,
    public_thread: str,
    messages: list[dict[str, Any]],
    *,
    control_store: Any | None = None,
    owner: str = "",
) -> None:
    """保存轨迹：优先写控制面 DB，失败回退到租户审计目录的 JSON 文件。"""
    scope = str(owner or tenant.user)
    if control_store is not None:
        try:
            control_store.save_session_transcript(
                scope, public_thread, messages, tenant=scope
            )
        except Exception:  # noqa: BLE001 - DB 失败回退文件
            _LOG.warning("写入 MySQL 会话轨迹失败，回退文件", exc_info=True)
        else:
            return
    _save_file(tenant, public_thread, messages)
