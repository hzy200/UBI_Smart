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
    return ControlStore(f"sqlite:///{tmp_path / 'control.db'}")


def test_unconfirmed_write_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    users = UserStore(store.engine, tenant="default")
    try:
        with without_confirmation():
            with pytest.raises(WriteNotConfirmed):
                users.create("alice", "password-123")
    finally:
        store.close()


def test_confirmed_write_is_allowed(tmp_path: Path) -> None:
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
    app = FastAPI()

    @app.post("/write")
    def write() -> dict[str, str]:
        confirmation = current_confirmation()
        return {
            "source": confirmation.source if confirmation else "",
            "action": confirmation.action if confirmation else "",
        }

    app.add_middleware(ControlWriteConfirmationMiddleware)
    payload = TestClient(app).post("/write").json()
    assert payload == {"source": "http", "action": "POST /write"}


def test_context_is_inherited_by_async_tasks_and_threads() -> None:
    async def run() -> tuple[str, str]:
        async def task() -> str:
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
