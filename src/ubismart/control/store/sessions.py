"""会话目录与工作区绑定。

从 `control/store.py` 拆出的聚合根 mixin；方法体未改动。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ubismart.control.schema import (
    ControlSession,
    ControlSessionTranscript,
    Workspace,
)

from .base import _now, _tags_from_text, _tags_to_text


class SessionsMixin:
    """`ControlStore` 的会话目录与工作区绑定。

    会话删除是**软删（tombstone）**：`deleted=1` 的行永不物理删除，
    `load_sessions` 把它单独放进“已删除 thread 集合”，让调用方在列表里过滤。
    普通 upsert 不会复活 tombstone，恢复必须走显式 restore 路径。
    """

    def load_sessions(
        self, tenant: str, owner: str = ""
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """返回（未删除会话，已删除 thread 集合）。

        只按 `tenant` 读取该租户的全部会话行，再在内存里按 `deleted` 分流：
        未删除行展开成用于重建会话配置的 dict，已删除行只贡献 thread id。
        只读查询，不开写事务。
        """
        with Session(self.engine) as session:
            rows = session.scalars(
                select(ControlSession).where(
                    ControlSession.tenant == str(tenant)
                )
            ).all()
        active: list[dict[str, Any]] = []
        deleted: set[str] = set()
        for row in rows:
            if row.deleted:
                deleted.add(row.thread_id)
                continue
            active.append(
                {
                    "thread_id": row.thread_id,
                    "owner": row.owner,
                    "workspace": row.workspace,
                    "workspace_id": row.workspace_id,
                    "workspace_kind": row.workspace_kind,
                    "a2l_id": row.a2l_id,
                    "root_handle": row.root_handle,
                    "access_mode": row.access_mode,
                    "model": row.model,
                    "provider": row.provider,
                    "uploaded_bytes": int(row.uploaded_bytes or 0),
                    "title": row.title,
                    "pinned": bool(row.pinned),
                    "archived": bool(row.archived),
                    "tags": _tags_from_text(row.tags),
                    "unread": bool(row.unread),
                    "last_message": row.last_message,
                }
            )
        return active, deleted

    def get_workspace(self, workspace_id: str) -> dict[str, Any] | None:
        """读取工作区元数据；会话配置重建时用它恢复 host 绑定。"""
        key = str(workspace_id or "")
        if not key:
            return None
        with Session(self.engine) as session:
            row = session.get(Workspace, key)
            if row is None:
                return None
            return {
                "workspace_id": row.workspace_id,
                "display_name": row.display_name,
                "kind": row.kind,
                "a2l_id": row.a2l_id,
                "root_handle": row.root_handle,
                "root_path": row.root_path,
                "status": row.status,
            }

    @staticmethod
    def _upsert_session_row(
        session: Session,
        tenant: str,
        data: dict[str, Any],
        now: str,
        owner: str = "",
    ) -> None:
        """在调用方事务内 upsert 一行会话；不自行提交。

        语义要点：
        - 缺 `thread_id` 直接跳过；新建行按 `(tenant, thread_id)` 定位。
        - 只覆盖 data 中出现的字段：`pinned/archived/tags/unread/last_message`
          采用“键存在才写”，避免局部更新把未提供的状态清空。
        - **绝不改 `deleted`**：普通 upsert 不复活 tombstone，恢复需显式 API。
        - 字符串字段按列宽截断（如 `workspace_id` 36、`root_handle` 128），
          防止超长输入在严格模式下写入失败。
        """
        thread_id = str(data.get("thread_id") or "")
        if not thread_id:
            return
        row = session.get(ControlSession, (str(tenant), thread_id))
        if row is None:
            row = ControlSession(
                tenant=str(tenant),
                thread_id=thread_id,
                owner=str(owner or tenant),
                created_at=now,
            )
            session.add(row)
        elif owner:
            row.owner = str(owner)
        row.workspace = str(data.get("workspace") or "")
        row.workspace_id = str(data.get("workspace_id") or "")[:36]
        row.workspace_kind = str(data.get("workspace_kind") or "")[:16]
        row.a2l_id = str(data.get("a2l_id") or "")[:64]
        row.root_handle = str(data.get("root_handle") or "")[:128]
        row.access_mode = str(data.get("access_mode") or "read_only")
        row.model = str(data.get("model") or "")
        row.provider = str(data.get("provider") or "")
        row.uploaded_bytes = int(data.get("uploaded_bytes") or 0)
        row.title = str(data.get("title") or "")
        if "pinned" in data:
            row.pinned = bool(data.get("pinned"))
        if "archived" in data:
            row.archived = bool(data.get("archived"))
        if "tags" in data:
            row.tags = _tags_to_text(data.get("tags"))
        if "unread" in data:
            row.unread = bool(data.get("unread"))
        if "last_message" in data:
            row.last_message = str(data.get("last_message") or "")[:160]
        # 普通 upsert 绝不复活 tombstone；需要恢复必须走显式 restore API。
        row.updated_at = now

    @staticmethod
    def _apply_tombstone(
        session: Session,
        tenant: str,
        thread_id: Any,
        now: str,
        owner: str = "",
    ) -> None:
        """在调用方事务内把会话标记为已删除；不物理删除行。

        行不存在时补建一条最小的 deleted 行（保留身份，供后续审计/索引关联）；
        存在时只置 `deleted=True` 并刷新 `updated_at`。无有效 thread id 时跳过。
        """
        thread = str(thread_id or "")
        if not thread:
            return
        row = session.get(ControlSession, (str(tenant), thread))
        if row is None:
            row = ControlSession(
                tenant=str(tenant),
                thread_id=thread,
                owner=str(owner or tenant),
                workspace="",
                created_at=now,
            )
            session.add(row)
        elif owner:
            row.owner = str(owner)
        row.deleted = True
        row.updated_at = now

    def save_sessions(
        self,
        tenant: str,
        sessions: list[dict[str, Any]],
        deleted: set[str],
        owner: str = "",
    ) -> None:
        """在一个事务里 upsert 会话并写入 tombstone。"""
        now = _now()
        with Session(self.engine) as session, session.begin():
            for data in sessions:
                self._upsert_session_row(
                    session, tenant, data, now, owner=owner
                )
            for thread_id in deleted:
                self._apply_tombstone(
                    session, tenant, thread_id, now, owner=owner
                )

    def save_session_transcript(
        self,
        owner: str,
        thread_id: str,
        messages: list[dict[str, Any]],
        *,
        tenant: str = "",
    ) -> None:
        """把完整 UI 轨迹写入控制面；同一 thread 覆盖旧轨迹。"""
        scope = str(tenant or owner)
        thread = str(thread_id or "")
        if not scope or not thread:
            return
        now = _now()
        payload = json.dumps(messages, ensure_ascii=False)
        with Session(self.engine) as session, session.begin():
            row = session.get(
                ControlSessionTranscript, (scope, thread)
            )
            if row is None:
                row = ControlSessionTranscript(
                    tenant=scope,
                    thread_id=thread,
                    owner=str(owner or scope),
                    created_at=now,
                )
                session.add(row)
            row.owner = str(owner or scope)
            row.messages = payload
            row.updated_at = now

    def load_session_transcript(
        self,
        owner: str,
        thread_id: str,
        *,
        tenant: str = "",
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], bool] | None:
        """读取轨迹；没有记录返回 None，便于调用方回退旧文件。"""
        scope = str(tenant or owner)
        thread = str(thread_id or "")
        if not scope or not thread:
            return None
        with Session(self.engine) as session:
            row = session.get(
                ControlSessionTranscript, (scope, thread)
            )
        if row is None:
            return None
        try:
            items = json.loads(row.messages or "[]")
        except ValueError:
            return [], False
        if not isinstance(items, list):
            return [], False
        cleaned = [item for item in items if isinstance(item, dict)]
        if limit is None or int(limit) <= 0:
            return cleaned, False
        total = len(cleaned)
        end = max(0, total - max(0, int(offset)))
        start = max(0, end - int(limit))
        return cleaned[start:end], start > 0
