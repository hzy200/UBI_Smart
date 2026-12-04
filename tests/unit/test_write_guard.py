"""控制面写入确认守卫。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from ubismart.control.accounts import UserStore
from ubismart.control.store import ControlStore
from ubismart.control.write_guard import (
    WriteNotConfirmed,
    confirmed_writes,
    current_confirmation,
    without_confirmation,
)
from ubismart.web.middleware import ControlWriteConfirmationMiddleware


def _store(tmp_path: Path) -> ControlStore:
    """在临时目录建一个独立的控制面库，避免用例之间互相污染。"""
    return ControlStore(f"sqlite:///{tmp_path / 'control.db'}")


def test_unconfirmed_write_is_rejected(tmp_path: Path) -> None:
    """在 without_confirmation 上下文里，控制面写入必须抛 WriteNotConfirmed。"""
    store = _store(tmp_path)
    users = UserStore(store.engine, tenant="default")
    try:
        with without_confirmation():
            with pytest.raises(WriteNotConfirmed):
                users.create("alice", "password-123")
    finally:
        store.close()


def test_confirmed_write_is_allowed(tmp_path: Path) -> None:
    """给出 confirmed_writes 确认后，写入被放行并真正落库。"""
    store = _store(tmp_path)
    users = UserStore(store.engine, tenant="default")
    try:
        with confirmed_writes(
            actor="tester", action="create user", source="test"
        ):
            row = users.create("alice", "password-123")
            assert row["username"] == "alice"
    finally:
        store.close()


def test_allowed_tables_limits_the_confirmation(tmp_path: Path) -> None:
    """allowed_tables 把确认收窄到指定表：写其它表被拒，写到允许表则放行。"""
    store = _store(tmp_path)
    users = UserStore(store.engine, tenant="default")
    try:
        with confirmed_writes(
            actor="tester",
            action="sessions only",
            source="test",
            allowed_tables={"control_auth_sessions"},
        ):
            with pytest.raises(WriteNotConfirmed):
                users.create("alice", "password-123")
        with confirmed_writes(
            actor="tester",
            action="users",
            source="test",
            allowed_tables={"control_users"},
        ):
            users.create("alice", "password-123")
    finally:
        store.close()


def test_audit_mode_allows_but_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """audit 模式下即使没有确认也放行写入（只记录，不拦截）。"""
    monkeypatch.setenv("AGENT_CONTROL_WRITE_GUARD", "audit")
    store = _store(tmp_path)
    users = UserStore(store.engine, tenant="default")
    try:
        with without_confirmation():
            row = users.create("alice", "password-123")
            assert row["username"] == "alice"
    finally:
        store.close()


def test_http_middleware_establishes_confirmation() -> None:
    """HTTP 中间件为每个请求建立确认上下文，source 记为 http、action 为方法+路径。"""
    app = FastAPI()

    @app.post("/write")
    def write() -> dict[str, str]:
        """返回当前请求建立的确认来源与动作。"""
        confirmation = current_confirmation()
        return {
            "source": confirmation.source if confirmation else "",
            "action": confirmation.action if confirmation else "",
        }

    app.add_middleware(ControlWriteConfirmationMiddleware)
    payload = TestClient(app).post("/write").json()
    assert payload == {"source": "http", "action": "POST /write"}


def test_context_is_inherited_by_async_tasks_and_threads() -> None:
    """确认上下文要能跨 asyncio 任务与线程池传播，否则并发写入会被误判未确认。"""
    async def run() -> tuple[str, str]:
        """在任务与线程中读取继承的确认上下文。"""
        async def task() -> str:
            """读取当前任务继承的确认来源。"""
            confirmation = current_confirmation()
            return confirmation.source if confirmation else ""

        threaded = await asyncio.to_thread(
            lambda: (
                current_confirmation().source
                if current_confirmation()
                else ""
            )
        )
        return await asyncio.create_task(task()), threaded

    with confirmed_writes(actor="tester", action="task", source="run"):
        assert asyncio.run(run()) == ("run", "run")
