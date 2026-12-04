"""M4：短期幂等键。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session

from ubismart.control.idempotency import (
    IdempotencyInFlight,
    IdempotencyStore,
    normalize_key,
)
from ubismart.control.schema import Base, IdempotencyKey


@pytest.fixture()
def store(tmp_path) -> IdempotencyStore:
    """构造并建表的临时 IdempotencyStore。"""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'control.db'}", future=True
    )
    Base.metadata.create_all(engine)
    return IdempotencyStore(engine)


def test_begin_finish_replays(store: IdempotencyStore) -> None:
    """同一 key 首次 begin 返回 None（可执行），finish 后 begin 回放结果。"""
    assert store.begin("k1", "scope") is None
    store.finish("k1", {"ok": True, "value": 1})
    assert store.begin("k1", "scope") == {"ok": True, "value": 1}


def test_in_flight_is_rejected(store: IdempotencyStore) -> None:
    """key 处于在途状态时，第二次 begin 抛 IdempotencyInFlight 而非重复执行。"""
    assert store.begin("k1", "scope") is None
    with pytest.raises(IdempotencyInFlight):
        store.begin("k1", "scope")


def test_abort_allows_retry(store: IdempotencyStore) -> None:
    """执行失败 abort 后 key 释放，允许用同一 key 重试。"""
    assert store.begin("k1", "scope") is None
    store.abort("k1")
    assert store.begin("k1", "scope") is None


def test_expired_key_can_be_reused(store: IdempotencyStore) -> None:
    """过期 key 视为不存在：暴力把 expires_at 改到过去后 begin 重新放行。"""
    assert store.begin("k1", "scope", ttl_s=600) is None
    store.finish("k1", {"ok": True})
    engine = store.engine
    past = (
        datetime.now(UTC) - timedelta(seconds=5)
    ).isoformat(timespec="microseconds")
    with Session(engine) as session, session.begin():
        session.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.key == "k1")
            .values(expires_at=past)
        )
    assert store.begin("k1", "scope") is None


def test_purge_expired(store: IdempotencyStore) -> None:
    """purge_expired 清掉已过期的 key，并返回删除条数。"""
    store.begin("k1", "scope")
    engine = store.engine
    past = (
        datetime.now(UTC) - timedelta(seconds=5)
    ).isoformat(timespec="microseconds")
    with Session(engine) as session, session.begin():
        session.execute(
            update(IdempotencyKey).values(expires_at=past)
        )
    assert store.purge_expired() == 1


def test_normalize_key() -> None:
    """key 去空白、空串仍为空，超长（>128）则拒绝，防止不同 key 被挤到一起。"""
    assert normalize_key("") == ""
    assert normalize_key("  abc  ") == "abc"
    with pytest.raises(ValueError):
        normalize_key("x" * 129)
