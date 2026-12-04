"""只读分享链接：已脱敏快照 + 哈希 token + 过期/撤销。"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from ubismart.control.schema import ControlShareLink

MAX_PAYLOAD_BYTES = 2_000_000
_PREFIX = "shr_"


def _now() -> str:
    """返回秒级 UTC ISO 时间串。"""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _digest(token: str) -> str:
    # 只存 token 的 SHA-256：库泄露也拿不到可用的分享链接明文。
    """返回 token 的 SHA-256 hex（库内不存明文）。"""
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _public(row: ControlShareLink) -> dict[str, Any]:
    """把分享行转成公开视图并计算是否仍有效。"""
    return {
        "id": row.id,
        "thread_id": row.thread_id,
        "title": row.title,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "expires_at": row.expires_at,
        "revoked_at": row.revoked_at,
        "views": int(row.views or 0),
        "active": not row.revoked_at
        and (not row.expires_at or row.expires_at > _now()),
    }


class ShareStore:
    """`control_share_links` 表的读写：匿名只读分享的创建、撤销与解析。

    `payload` 是调用方预先脱敏过的快照；本层只负责限额、哈希 token、
    过期/撤销校验与浏览量计数，不做脱敏。token 明文只在 `create` 返回一次。
    """

    def __init__(self, engine: Engine) -> None:
        """保存数据库引擎。"""
        self.engine = engine

    def create(
        self,
        tenant: str,
        *,
        thread_id: str,
        created_by: str,
        title: str,
        payload: dict[str, Any],
        expires_in_days: int = 7,
    ) -> tuple[dict[str, Any], str]:
        """创建分享链接，返回 `(公开视图, 明文 token)`。

        `payload` 序列化后不得超过 2MB；有效期夹在 1–30 天。
        """
        text = json.dumps(payload, ensure_ascii=False)
        if len(text.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ValueError("分享快照超过 2MB，请减少会话长度")
        token = _PREFIX + secrets.token_urlsafe(32)
        days = max(1, min(30, int(expires_in_days or 7)))
        now = datetime.now(UTC)
        row = ControlShareLink(
            id=secrets.token_hex(16),
            token_hash=_digest(token),
            tenant=str(tenant or ""),
            thread_id=str(thread_id or ""),
            created_by=str(created_by or ""),
            title=str(title or "")[:160],
            payload=text,
            created_at=now.isoformat(timespec="seconds"),
            expires_at=(now + timedelta(days=days)).isoformat(
                timespec="seconds"
            ),
            revoked_at="",
            views=0,
        )
        with Session(self.engine) as session, session.begin():
            session.add(row)
            session.flush()
            return _public(row), token

    def list(self, tenant: str, thread_id: str) -> list[dict[str, Any]]:
        """列出某会话的分享记录（不含 token/payload），按创建时间倒序。"""
        with Session(self.engine) as session:
            rows = session.scalars(
                select(ControlShareLink)
                .where(
                    ControlShareLink.tenant == str(tenant or ""),
                    ControlShareLink.thread_id == str(thread_id or ""),
                )
                .order_by(ControlShareLink.created_at.desc())
            ).all()
            return [_public(row) for row in rows]

    def revoke(self, tenant: str, share_id: str) -> bool:
        """撤销分享；已撤销或不属于该租户时返回 False（幂等且不越权）。"""
        with Session(self.engine) as session, session.begin():
            result = session.execute(
                update(ControlShareLink)
                .where(
                    ControlShareLink.id == str(share_id),
                    ControlShareLink.tenant == str(tenant or ""),
                    ControlShareLink.revoked_at == "",
                )
                .values(revoked_at=_now())
            )
            return bool(result.rowcount)

    def resolve(self, token: str) -> dict[str, Any] | None:
        """按明文 token 解析分享内容并自增浏览量。

        已撤销、已过期或不存在都返回 None；成功时返回脱敏后 payload。
        """
        digest = _digest(token)
        if not digest:
            return None
        now = _now()
        with Session(self.engine) as session, session.begin():
            row = session.scalar(
                select(ControlShareLink).where(
                    ControlShareLink.token_hash == digest
                )
            )
            if row is None or row.revoked_at:
                return None
            if row.expires_at and row.expires_at <= now:
                return None
            row.views = int(row.views or 0) + 1
            try:
                payload = json.loads(row.payload or "{}")
            except ValueError:
                payload = {}
            return {
                "id": row.id,
                "title": row.title,
                "created_at": row.created_at,
                "expires_at": row.expires_at,
                "views": int(row.views),
                "payload": payload if isinstance(payload, dict) else {},
            }
