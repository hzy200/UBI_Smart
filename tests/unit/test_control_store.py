"""Phase B1/B2：A2 控制面的 schema、会话目录与迁移。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from ubismart import web
from ubismart.config import Settings
from ubismart.control.schema import (
    Base,
    ControlAuditIndex,
    ControlSession,
)
from ubismart.control.store import ControlStore


def _url(tmp_path: Path) -> str:
    """指向临时目录下 SQLite 文件的连接串。"""
    return f"sqlite:///{tmp_path / 'control.db'}"


def test_schema_is_mysql_compatible_and_versioned(tmp_path) -> None:
    """表集合齐全，且 DDL 能在 MySQL 方言下编译（生产用 MySQL）。"""
    store = ControlStore(_url(tmp_path))
    tables = set(Base.metadata.tables)
    assert {
        "control_sessions",
        "control_runs",
        "control_audit_index",
        "control_provider_profiles",
        "control_usage_daily",
        "control_meta",
        "control_users",
        "control_auth_sessions",
        "control_auth_events",
        "control_provider_keys",
        "control_user_quotas",
        "control_user_usage_daily",
        "control_quota_reservations",
        "control_usage_events",
        "control_usage_cursor",
    } <= tables
    ddl = str(
        CreateTable(ControlSession.__table__).compile(dialect=mysql.dialect())
    )
    assert "control_sessions" in ddl
    assert "tenant" in ddl and "thread_id" in ddl
    store.close()


def test_session_rows_roundtrip_and_tombstone(tmp_path) -> None:
    """会话行按租户读写；删除写墓碑，其他租户看不到。"""
    store = ControlStore(_url(tmp_path))
    store.save_sessions(
        "alice",
        [
            {
                "thread_id": "t1",
                "workspace": "/home/alice/ws",
                "access_mode": "read_only",
                "model": "m",
                "provider": "p",
                "uploaded_bytes": 12,
                "title": "第一",
            }
        ],
        set(),
    )
    rows, deleted = store.load_sessions("alice")
    assert rows[0]["thread_id"] == "t1"
    assert rows[0]["title"] == "第一"
    assert deleted == set()
    assert store.load_sessions("bob") == ([], set())

    store.save_sessions("alice", [], {"t1"})
    rows, deleted = store.load_sessions("alice")
    assert rows == []
    assert deleted == {"t1"}
    store.close()


def test_session_owner_and_tombstone_are_sticky(tmp_path) -> None:
    """owner 落库；已删除的墓碑不能被普通 upsert 复活。"""
    store = ControlStore(_url(tmp_path))
    store.save_sessions(
        "alice",
        [{"thread_id": "t1", "title": "第一"}],
        set(),
        owner="alice",
    )
    rows, _ = store.load_sessions("alice", owner="alice")
    assert rows[0]["owner"] == "alice"

    store.save_sessions("alice", [], {"t1"}, owner="alice")
    # 普通 upsert 不得复活 tombstone。
    store.save_sessions(
        "alice",
        [{"thread_id": "t1", "title": "复活尝试"}],
        set(),
        owner="alice",
    )
    rows, deleted = store.load_sessions("alice", owner="alice")
    assert rows == []
    assert deleted == {"t1"}
    store.close()


def test_session_transcript_roundtrip_and_pagination(tmp_path) -> None:
    """转录分页：offset 从尾部（最新）计数，并提示是否还有更多。"""
    store = ControlStore(_url(tmp_path))
    messages = [
        {"role": "user", "text": f"m{index}"} for index in range(5)
    ]
    store.save_session_transcript(
        "alice", "t1", messages, tenant="alice"
    )
    head, more = store.load_session_transcript(
        "alice", "t1", tenant="alice", limit=2, offset=0
    )
    assert [item["text"] for item in head] == ["m3", "m4"]
    assert more is True

    tail, more = store.load_session_transcript(
        "alice", "t1", tenant="alice", limit=2, offset=4
    )
    assert [item["text"] for item in tail] == ["m0"]
    assert more is False

    assert (
        store.load_session_transcript("bob", "t1", tenant="bob")
        is None
    )
    store.close()


def _settings(tmp_path: Path, *, db: bool = True) -> Settings:
    """构造 Web 设置；db=False 时不配控制面数据库，用于文件回退路径。"""
    return Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
        control_db_url=_url(tmp_path) if db else "",
    )


def test_web_sessions_survive_restart_with_control_db(tmp_path) -> None:
    """配了控制面数据库后，会话标题/删除在 app 重启后仍从库里恢复。"""
    settings = _settings(tmp_path)
    client = TestClient(web.create_app(settings))
    created = client.post(
        "/api/sessions",
        json={"thread_id": "t1", "workspace": "/tmp/ws"},
    )
    assert created.status_code == 200
    assert (
        client.post(
            "/api/sessions/t1/rename", json={"title": "数据库标题"}
        ).status_code
        == 200
    )
    client.post("/api/sessions", json={"thread_id": "t2"})

    # 新 app 实例模拟 A2 重启；配置必须来自数据库而不是进程内存。
    restarted = TestClient(web.create_app(settings))
    rows = restarted.get("/api/sessions").json()["sessions"]
    titles = {row["thread_id"]: row["title"] for row in rows}
    assert titles["t1"] == "数据库标题"
    assert "t2" in titles

    assert restarted.delete("/api/sessions/t1").status_code == 200
    second_restart = TestClient(web.create_app(settings))
    rows = second_restart.get("/api/sessions").json()["sessions"]
    assert "t1" not in {row["thread_id"] for row in rows}
    assert "t2" in {row["thread_id"] for row in rows}

    store = ControlStore(_url(tmp_path), auto_create=False)
    assert store.count_sessions("local") == 2  # t1 tombstone + t2
    store.close()


def test_legacy_json_is_imported_once(tmp_path) -> None:
    """旧的 gui-sessions.json 会一次性迁入数据库，迁移后以库为准。"""
    settings = _settings(tmp_path)
    audit = tmp_path / "audit"
    audit.mkdir(parents=True)
    (audit / "gui-sessions.json").write_text(
        json.dumps(
            [
                {
                    "thread_id": "legacy",
                    "workspace": "/tmp/legacy",
                    "access_mode": "read_only",
                    "title": "旧会话",
                }
            ]
        ),
        encoding="utf-8",
    )
    client = TestClient(web.create_app(settings))
    rows = client.get("/api/sessions").json()["sessions"]
    assert any(row["thread_id"] == "legacy" for row in rows)

    store = ControlStore(_url(tmp_path), auto_create=False)
    active, deleted = store.load_sessions("local")
    assert [row["thread_id"] for row in active] == ["legacy"]
    assert deleted == set()
    store.close()


def test_without_db_behavior_stays_file_based(tmp_path) -> None:
    """未配置数据库时保持旧的 JSON 文件行为，control_store 为 None。"""
    settings = _settings(tmp_path, db=False)
    app = web.create_app(settings)
    assert app.state.control_store is None
    client = TestClient(app)
    client.post("/api/sessions", json={"thread_id": "file1"})
    path = tmp_path / "audit" / "gui-sessions.json"
    assert path.is_file()
    assert "file1" in path.read_text(encoding="utf-8")


def test_audit_index_is_idempotent(tmp_path) -> None:
    """同一批审计重复写入只有首次生效，返回新增条数。"""
    store = ControlStore(_url(tmp_path))
    rows = [
        {
            "hash": "h1",
            "ts": "2026-01-01T00:00:00+00:00",
            "thread_id": "t1",
            "kind": "tool_call",
            "tool": "shell_exec",
            "level": "L0",
            "decision": "auto",
            "ok": True,
        }
    ]
    assert store.index_audit("local", rows) == 1
    assert store.index_audit("local", rows) == 0
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    with Session(store.engine) as session:
        count = session.scalar(
            select(func.count()).select_from(ControlAuditIndex)
        )
    assert count == 1
    store.close()


def test_audit_index_only_checks_the_current_batch(tmp_path) -> None:
    """去重只针对本批，不因历史已存在就报错；同批重复 hash 也只插一次。"""
    store = ControlStore(_url(tmp_path))
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    def row(value: str) -> dict:
        """构造一条审计行供索引去重测试。"""
        return {
            "hash": value,
            "ts": "2026-01-01T00:00:00+00:00",
            "thread_id": "t1",
            "kind": "tool_call",
            "tool": "shell_exec",
            "level": "L0",
            "decision": "auto",
            "ok": True,
        }

    # 已有 1000 条历史记录；下一批包含 999 条旧记录 + 1 条新记录。
    assert store.index_audit("local", [row(f"h{i}") for i in range(1000)]) == 1000
    assert store.index_audit(
        "local", [row(f"h{i}") for i in range(999)] + [row("new")]
    ) == 1
    # 同一批里的重复 hash 也只能插入一次。
    assert store.index_audit("local", [row("dup"), row("dup")]) == 1

    with Session(store.engine) as session:
        count = session.scalar(
            select(func.count()).select_from(ControlAuditIndex)
        )
    assert count == 1002
    store.close()


def test_control_store_rejects_empty_url() -> None:
    """空连接串直接报错，避免静默落到错误的默认库。"""
    with pytest.raises(ValueError):
        ControlStore("")


def test_mysql_engine_uses_bounded_pool() -> None:
    """MySQL 引擎用有界连接池（池大小 5），防止连接数失控。"""
    pytest.importorskip("pymysql")
    store = ControlStore(
        "mysql+pymysql://u:p@127.0.0.1:3306/coding_agent",
        auto_create=False,
    )
    try:
        assert store.engine.pool.size() == 5
    finally:
        store.close()


def test_tag_helpers_are_defensive() -> None:
    """标签序列化/反序列化对非法 JSON、非列表、空白项都要容错。"""
    from ubismart.control.store import _tags_from_text, _tags_to_text

    assert _tags_from_text("not-json") == []
    assert _tags_from_text('{"a": 1}') == []
    assert _tags_from_text('["a", " ", "a", "b"]') == ["a", "a", "b"]
    assert _tags_to_text("not-a-list") == "[]"


def test_get_workspace_and_tombstones(tmp_path) -> None:
    """工作区查询跳过空 id/未注册；空 thread/墓碑 id 被忽略，未知墓碑照记。"""
    from sqlalchemy.orm import Session

    from ubismart.control.schema import Workspace

    store = ControlStore(_url(tmp_path))
    assert store.get_workspace("") is None
    assert store.get_workspace("missing") is None

    with Session(store.engine) as session, session.begin():
        session.add(
            Workspace(
                workspace_id="w1",
                tenant="alice",
                owner="alice",
                slug="demo",
                display_name="Demo",
                kind="sandbox",
                status="active",
            )
        )
    row = store.get_workspace("w1")
    assert row["display_name"] == "Demo"
    assert row["kind"] == "sandbox"

    # 空 thread / 空 tombstone 直接跳过；未知 tombstone 仍要落一条。
    store.save_sessions("alice", [{"thread_id": ""}], {""})
    assert store.load_sessions("alice") == ([], set())
    store.save_sessions("alice", [], {"ghost"})
    rows, deleted = store.load_sessions("alice")
    assert rows == []
    assert deleted == {"ghost"}
    store.close()


def test_usage_record_skips_incomplete_records(tmp_path) -> None:
    """不完整/无 hash 的用量记录被跳过，返回 0 而非抛错。"""
    from sqlalchemy.orm import Session

    store = ControlStore(_url(tmp_path))
    with Session(store.engine) as session, session.begin():
        assert store._apply_usage_record(
            session, "default", "alice", {"kind": "tool_call"}
        ) == 0
        assert store._apply_usage_record(
            session, "default", "alice", {"kind": "run_end"}
        ) == 0
        assert store._apply_usage_record(
            session,
            "default",
            "alice",
            {"kind": "run_end", "hash": "h1"},
        ) == 0
    store.close()


def test_purge_usage_events(tmp_path) -> None:
    """按截止日期清理旧的用量事件，返回删除条数，重复清理返回 0。"""
    from sqlalchemy.orm import Session

    from ubismart.control.schema import ControlUsageEvent

    store = ControlStore(_url(tmp_path))
    with Session(store.engine) as session, session.begin():
        session.add(
            ControlUsageEvent(
                tenant="default",
                record_hash="h1",
                ts="2020-01-01T00:00:00+00:00",
            )
        )
    assert store.purge_usage_events("2021-01-01") == 1
    assert store.purge_usage_events("2021-01-01") == 0
    store.close()


def test_session_transcript_roundtrip_and_truncation(tmp_path) -> None:
    """转录无损往返；limit 限制返回尾部若干条并标记被截断。"""
    store = ControlStore(_url(tmp_path))
    messages = [{"role": "user", "content": str(index)} for index in range(3)]
    store.save_session_transcript("alice", "t1", messages)

    items, truncated = store.load_session_transcript("alice", "t1")
    assert items == messages
    assert truncated is False

    tail, truncated = store.load_session_transcript("alice", "t1", limit=2)
    assert tail == messages[-2:]
    assert truncated is True
    store.close()


def test_session_transcript_ignores_empty_scope_or_thread(tmp_path) -> None:
    """空租户/空 thread 直接 no-op，不能写入一行无主轨迹。"""
    store = ControlStore(_url(tmp_path))
    store.save_session_transcript("", "t1", [{"role": "user"}])

    assert store.load_session_transcript("", "t1") is None
    assert store.load_session_transcript("alice", "") is None
    store.close()


def _corrupt_transcript(store, payload: str) -> None:
    """直接改写库里的转录文本，模拟脏数据。"""
    from sqlalchemy.orm import Session

    from ubismart.control.schema import ControlSessionTranscript

    with Session(store.engine) as session, session.begin():
        row = session.get(ControlSessionTranscript, ("alice", "t1"))
        assert row is not None
        row.messages = payload


def test_session_transcript_corrupt_payload_returns_empty(tmp_path) -> None:
    """坏 JSON 不能让会话列表/恢复路径炸掉。"""
    store = ControlStore(_url(tmp_path))
    store.save_session_transcript("alice", "t1", [{"role": "user"}])
    _corrupt_transcript(store, "{not json")

    assert store.load_session_transcript("alice", "t1") == ([], False)
    store.close()


def test_session_transcript_non_list_payload_returns_empty(tmp_path) -> None:
    """合法 JSON 但不是列表时也按空转录返回，不向下游抛结构错误。"""
    store = ControlStore(_url(tmp_path))
    store.save_session_transcript("alice", "t1", [{"role": "user"}])
    _corrupt_transcript(store, '{"role": "user"}')

    assert store.load_session_transcript("alice", "t1") == ([], False)
    store.close()
