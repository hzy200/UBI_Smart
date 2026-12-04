"""个人访问令牌（PAT）。

只保存 token 的 sha256；明文只在创建响应里出现一次。scope 只允许
`read` / `run` / `audit`，具体路由映射在 `web/auth.py`。
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from ubismart.control.schema import ControlApiToken

SCOPES = ("read", "run", "audit")
_PREFIX = "ca_pat_"


def _now() -> str:
    """当前 UTC 秒级 ISO 时间戳，统一库内时间格式。"""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _digest(token: str) -> str:
    """对 PAT 明文做 sha256；库中只存该摘要，明文不落库。"""
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def normalize_scopes(raw: Any) -> tuple[str, ...]:
    """把 scope 输入（逗号串或可迭代）规范成去重、按 `SCOPES` 排序的元组。

    空项被丢弃、大小写归一；出现未知 scope 抛 `ValueError`。返回值顺序固定，
    便于比较与落库。合法 scope 仅 `read` / `run` / `audit`。
    """
    if isinstance(raw, str):
        items = raw.split(",")
    else:
        items = list(raw or [])
    values = {
        str(item).strip().lower()
        for item in items
        if str(item).strip()
    }
    unknown = values - set(SCOPES)
    if unknown:
        raise ValueError(f"未知 scope：{','.join(sorted(unknown))}")
    return tuple(scope for scope in SCOPES if scope in values)


def _public(row: ControlApiToken) -> dict[str, Any]:
    """把 PAT 行投影为对外字典；刻意不含 `token_hash`，只给展示用前缀。"""
    return {
        "id": row.id,
        "name": row.name,
        "prefix": row.prefix,
        "scopes": [
            item for item in str(row.scopes or "").split(",") if item
        ],
        "created_at": row.created_at,
        "last_used_at": row.last_used_at,
        "expires_at": row.expires_at,
        "revoked_at": row.revoked_at,
    }


class ApiTokenStore:
    """个人访问令牌（PAT）的存储与解析。

    PAT 绑定到用户名（`tenant` 列复用为用户名），用于服务账号式的 Bearer
    认证；只存 token 的 sha256 与展示前缀。`expires_in_days=0` 表示不过期。
    """

    def __init__(self, engine: Engine) -> None:
        """绑定数据库引擎。"""
        self.engine = engine

    def create(
        self,
        *,
        username: str,
        user_id: str = "",
        name: str,
        scopes: Any,
        expires_in_days: int = 0,
    ) -> tuple[dict[str, Any], str]:
        """创建 PAT，返回 `(对外字典, 明文 token)`。

        明文 token 只在此出现一次，之后无法再取回。必须绑定用户且至少一个
        scope，否则抛 `ValueError`。`expires_in_days<=0` 视为永不过期。
        """
        owner = str(username or "")
        if not owner:
            raise ValueError("PAT 必须绑定用户")
        selected = normalize_scopes(scopes)
        if not selected:
            raise ValueError("至少选择一个 scope")
        token = _PREFIX + secrets.token_urlsafe(32)
        now = _now()
        days = max(0, int(expires_in_days or 0))
        expires = (
            (datetime.now(UTC) + timedelta(days=days))
            .isoformat(timespec="seconds")
            if days
            else ""
        )
        row = ControlApiToken(
            id=secrets.token_hex(16),
            tenant=owner,
            user_id=str(user_id or ""),
            name=str(name or "").strip()[:64] or "PAT",
            token_hash=_digest(token),
            prefix=f"{token[:12]}…{token[-4:]}",
            scopes=",".join(selected),
            created_at=now,
            last_used_at="",
            expires_at=expires,
            revoked_at="",
        )
        with Session(self.engine) as session, session.begin():
            session.add(row)
            session.flush()
            return _public(row), token

    def list(self, username: str) -> list[dict[str, Any]]:
        """列出该用户的全部 PAT（含已吊销/已过期），按创建时间倒序。"""
        with Session(self.engine) as session:
            rows = session.scalars(
                select(ControlApiToken)
                .where(ControlApiToken.tenant == str(username or ""))
                .order_by(ControlApiToken.created_at.desc())
            ).all()
            return [_public(row) for row in rows]

    def revoke(self, username: str, token_id: str) -> bool:
        """吊销属于该用户的指定 PAT；返回是否真的改了行（越权/已吊销为 `False`）。"""
        now = _now()
        with Session(self.engine) as session, session.begin():
            result = session.execute(
                update(ControlApiToken)
                .where(
                    ControlApiToken.id == str(token_id),
                    ControlApiToken.tenant == str(username or ""),
                    ControlApiToken.revoked_at == "",
                )
                .values(revoked_at=now)
            )
            return bool(result.rowcount)

    def resolve(self, token: str) -> dict[str, Any] | None:
        """按明文 token 解析为 `{username, user_id, scopes}`；无效/吊销/过期返回 `None`。

        命中时惰性更新 `last_used_at`（距上次超过 60 秒才写库，避免高频请求
        每次都产生一次写事务）。
        """
        digest = _digest(token)
        if not digest:
            return None
        now = _now()
        with Session(self.engine) as session, session.begin():
            row = session.scalar(
                select(ControlApiToken).where(
                    ControlApiToken.token_hash == digest
                )
            )
            if row is None or row.revoked_at:
                return None
            if row.expires_at and row.expires_at <= now:
                return None
            # 高频请求不每次写库：距上次记录超过 60 秒才更新。
            stale = (
                not row.last_used_at
                or row.last_used_at
                < (
                    datetime.now(UTC) - timedelta(seconds=60)
                ).isoformat(timespec="seconds")
            )
            if stale:
                row.last_used_at = now
            return {
                "username": row.tenant,
                "user_id": row.user_id,
                "scopes": tuple(
                    item
                    for item in str(row.scopes or "").split(",")
                    if item
                ),
            }
