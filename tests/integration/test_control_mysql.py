"""真实 MySQL 的控制面契约（迁移 / store / 备份恢复）。

**必须显式**指向一个独立测试库（库名必须包含 test）：

    AGENT_TEST_MYSQL_URL=mysql+pymysql://root:...@127.0.0.1:3306/coding_agent_test \
        pytest -m mysql

不会回退到 `.env` 的 `AGENT_CONTROL_DB_URL`：本测试会 DROP 全部表，
复用业务库会把登录账号一起清空。即使显式设置，与 `.env` 指向同一个
数据库时也直接跳过。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from ubismart.control.accounts import SessionStore, UserStore
from ubismart.control.backup import backup, restore
from ubismart.control.credentials import CredentialStore
from ubismart.control.migrate import (
    alembic_config,
    current_revision,
    upgrade,
)
from ubismart.control.store import ControlStore

pytestmark = pytest.mark.mysql


def _same_database(left: str, right: str) -> bool:
    """只比较后端/主机/端口/库名；不要求账号相同。"""
    a = make_url(left)
    b = make_url(right)
    return (
        a.get_backend_name(),
        a.host,
        a.port,
        a.database,
    ) == (
        b.get_backend_name(),
        b.host,
        b.port,
        b.database,
    )


def _url() -> str:
    """取测试库 URL；缺配置、库名不含 test、或与业务库同库时跳过。"""
    url = os.environ.get("AGENT_TEST_MYSQL_URL", "").strip()
    if not url:
        pytest.skip(
            "未设置 AGENT_TEST_MYSQL_URL（不会复用 .env 的控制面库）"
        )
    database = make_url(url).database or ""
    if "test" not in database:
        pytest.skip("测试库名必须包含 test，避免误删业务库")
    from ubismart.config import Settings

    app_url = str(Settings().control_db_url or "").strip()
    if app_url and _same_database(app_url, url):
        pytest.skip(
            "AGENT_TEST_MYSQL_URL 与 .env 的控制面库是同一个数据库，"
            "本测试会 DROP 全部表，拒绝执行"
        )
    return url


def _reset(url: str) -> None:
    """清空测试库：DROP 掉所有表，保证每个用例从零开始。"""
    engine = create_engine(url, future=True)
    try:
        with engine.begin() as connection:
            rows = connection.execute(text("SHOW TABLES")).scalars().all()
            for name in rows:
                connection.execute(text(f"DROP TABLE `{name}`"))
    finally:
        engine.dispose()


def _head(url: str) -> str:
    """读取迁移脚本的当前 head 版本号。"""
    head = ScriptDirectory.from_config(alembic_config(url)).get_current_head()
    assert head
    return str(head)


def test_mysql_upgrade_store_backup_restore(tmp_path: Path) -> None:
    """迁移、账号/会话/凭据/配额写入、备份与恢复在真实 MySQL 上闭环。"""
    url = _url()
    _reset(url)
    head = _head(url)
    try:
        assert upgrade(url) == {
            "action": "upgrade",
            "revision": head,
        }
        store = ControlStore(url, auto_create=False)
        assert store.ping()
        store.save_sessions(
            "local", [{"thread_id": "t1", "title": "before"}], set()
        )
        rows, _ = store.load_sessions("local")
        assert rows[0]["title"] == "before"

        users = UserStore(store.engine)
        user = users.create("alice", "password-123", email="a@example.com")
        assert users.authenticate("alice", "password-123")["id"] == user["id"]
        sessions = SessionStore(store.engine)
        token = sessions.create(user["id"])
        assert sessions.resolve(token["token"])[0]["username"] == "alice"

        credentials = CredentialStore(store.engine, b"k" * 32)
        credentials.set("default", "alice", "deepseek", "sk-mysql-1234")
        assert credentials.get("default", "alice", "deepseek") == "sk-mysql-1234"

        store.set_quota(
            "default",
            "alice",
            daily_tokens=1000,
            daily_cost_cny=7.2,
            enabled=True,
        )
        reservation = store.reserve_quota(
            "default", "alice", "2026-10-28", tokens=200
        )
        assert reservation["tokens"] == 200
        store.settle_quota(reservation["id"])
        store.record_usage(
            "default",
            "alice",
            [
                {
                    "kind": "run_end",
                    "hash": "mysql-h1",
                    "thread_id": "t1",
                    "run_epoch": "e1",
                    "ts": "2026-10-28T10:00:00+00:00",
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cost_usd": 0.01,
                }
            ],
        )
        assert store.get_usage_day(
            "default", "alice", "2026-10-28"
        )["tokens"] == 120

        result = backup(url, tmp_path, keep=2)
        assert result.kind == "mysql"
        assert Path(result.path).is_file()

        store.save_sessions(
            "local", [{"thread_id": "t1", "title": "after"}], set()
        )
        store.close()

        restore(url, result.path, backup_current=False)
        store = ControlStore(url, auto_create=False)
        rows, _ = store.load_sessions("local")
        assert rows[0]["title"] == "before"
        assert UserStore(store.engine).authenticate(
            "alice", "password-123"
        )["id"] == user["id"]
        assert store.get_usage_day(
            "default", "alice", "2026-10-28"
        )["tokens"] == 120
        assert (
            CredentialStore(store.engine, b"k" * 32).get(
                "default", "alice", "deepseek"
            )
            == "sk-mysql-1234"
        )
        store.close()
        assert current_revision(url) == head
    finally:
        _reset(url)


def test_mysql_control_users_before_delete_trigger_blocks_delete() -> None:
    """0020 的 BEFORE DELETE 触发器让账号删除在数据库层直接失败。"""
    url = _url()
    _reset(url)
    try:
        upgrade(url)
        store = ControlStore(url, auto_create=False)
        try:
            UserStore(store.engine).create(
                "deleteme", "password-123", email="d@example.com"
            )
            with pytest.raises(DBAPIError):
                with store.engine.begin() as connection:
                    connection.execute(
                        text(
                            "DELETE FROM control_users "
                            "WHERE username = 'deleteme'"
                        )
                    )
            with store.engine.connect() as connection:
                remaining = connection.execute(
                    text(
                        "SELECT COUNT(*) FROM control_users "
                        "WHERE username = 'deleteme'"
                    )
                ).scalar_one()
            assert remaining == 1
        finally:
            store.close()
    finally:
        _reset(url)
