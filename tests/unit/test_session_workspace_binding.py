"""RFC-0001：会话绑定 workspace_id、绑定不可变与旧路径兼容。"""

from __future__ import annotations

import threading
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import current_user
from ubismart.web.models import SessionConfig
from ubismart.web.routes.sessions import (
    SessionDeps,
    register_session_routes,
)

WORKSPACE_ID = "11111111-1111-1111-1111-111111111111"
ROOT = "/srv/ws/alice/alice/demo"


class _Runtimes:
    """运行注册表桩：始终返回「无活跃 run」，绕过并发占用检查。"""

    def contains(self, _key) -> bool:
        """始终返回 False，表示对应会话没有活跃 run。"""
        return False


def _deps(
    configs: dict,
    *,
    registry_enabled: bool,
    bind_row: dict | None = None,
    access_limit=None,
) -> SessionDeps:
    """用闭包桩组装 SessionDeps，支持注入绑定行与访问上限。"""
    store: dict[tuple[str, str], SessionConfig] = configs

    def config_for(_user, _tenant, thread_id, *, create=False):
        """按用户与线程 id 从配置表读取会话配置。"""
        return store.get((_user.name, thread_id))

    def set_config(user, _tenant, config):
        """把会话配置写回内存配置表。"""
        store[(user.name, config.thread_id)] = config

    def bind_workspace(_user, workspace_id):
        """模拟工作区绑定：仅当 id 匹配注入行时返回，否则 404。"""
        if bind_row is None or workspace_id != bind_row["workspace_id"]:
            raise HTTPException(status_code=404, detail="工作区不存在")
        return bind_row

    tenant = SimpleNamespace(user="alice", workspace="/tmp/legacy")

    return SessionDeps(
        tenant=lambda _user: tenant,
        sweep_expired=_noop,
        load_configs=lambda *_args: None,
        config_for=config_for,
        set_config=set_config,
        persist_configs=lambda *_args: None,
        effective_access=lambda config: (
            config.access_mode if config else "read_only"
        ),
        capabilities=lambda _config: {},
        reject_deleted=lambda *_args: None,
        reject_active=lambda *_args: None,
        reject_db_degraded=lambda: None,
        rate_limit=lambda _user: None,
        resolve_workspace=lambda _name, ws: ws or "/tmp/legacy",
        bind_workspace=bind_workspace,
        registry_enabled=registry_enabled,
        validate_provider=lambda *_args: None,
        agent_json=_noop,
        ops_runtime=lambda *_args: None,
        agent_client=None,
        allow_write=False,
        registry_lock=threading.Lock(),
        session_configs=store,
        deleted_sessions=set(),
        runtimes=_Runtimes(),
        **(
            {"access_limit": access_limit}
            if access_limit is not None
            else {}
        ),
    )


async def _noop(*_args, **_kwargs):
    """异步空操作回调，用作不关心的依赖桩。"""
    return None


def _client(deps: SessionDeps) -> TestClient:
    """构建注册了会话路由、以 alice 身份注入的测试客户端。"""
    app = FastAPI()
    register_session_routes(app, deps)
    app.dependency_overrides[current_user] = lambda: AuthUser(name="alice")
    return TestClient(app)


def test_bind_registered_workspace() -> None:
    """注册表开启时按 workspace_id 绑定，根路径取自工作区登记行。"""
    configs: dict = {}
    row = {
        "workspace_id": WORKSPACE_ID,
        "root_path": ROOT,
        "status": "active",
    }
    client = _client(
        _deps(configs, registry_enabled=True, bind_row=row)
    )
    response = client.post(
        "/api/sessions",
        json={"thread_id": "t1", "workspace_id": WORKSPACE_ID},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["workspace"] == ROOT
    assert payload["workspace_id"] == WORKSPACE_ID
    assert configs[("alice", "t1")].workspace_id == WORKSPACE_ID


def test_bind_registered_host_workspace_keeps_handle_fields() -> None:
    """host 工作区无根路径，改存 kind/a2l_id/root_handle 不透明句柄。"""
    configs: dict = {}
    row = {
        "workspace_id": WORKSPACE_ID,
        "root_path": "",
        "kind": "host",
        "a2l_id": "a2l-1",
        "root_handle": "h-1",
        "status": "active",
    }
    client = _client(
        _deps(configs, registry_enabled=True, bind_row=row)
    )
    response = client.post(
        "/api/sessions",
        json={"thread_id": "t1", "workspace_id": WORKSPACE_ID},
    )
    assert response.status_code == 200
    config = configs[("alice", "t1")]
    assert config.workspace_kind == "host"
    assert config.a2l_id == "a2l-1"
    assert config.root_handle == "h-1"


def test_registry_requires_workspace_id() -> None:
    """注册表开启后只给路径不给 workspace_id 是 400，必须先登记工作区。"""
    client = _client(_deps({}, registry_enabled=True))
    response = client.post(
        "/api/sessions",
        json={"thread_id": "t1", "workspace": "/tmp/whatever"},
    )
    assert response.status_code == 400


def test_unknown_workspace_is_404() -> None:
    """绑定不存在的 workspace_id 返回 404。"""
    client = _client(_deps({}, registry_enabled=True, bind_row=None))
    response = client.post(
        "/api/sessions",
        json={"thread_id": "t1", "workspace_id": WORKSPACE_ID},
    )
    assert response.status_code == 404


def test_binding_is_immutable() -> None:
    """已绑定的会话再换 workspace_id 返回 409，不允许中途改绑。"""
    configs = {
        ("alice", "t1"): SessionConfig(
            thread_id="t1",
            workspace=ROOT,
            workspace_id=WORKSPACE_ID,
        )
    }
    client = _client(
        _deps(configs, registry_enabled=True, bind_row=None)
    )
    response = client.post(
        "/api/sessions",
        json={
            "thread_id": "t1",
            "workspace_id": "22222222-2222-2222-2222-222222222222",
        },
    )
    assert response.status_code == 409


def test_registry_off_keeps_legacy_workspace_path() -> None:
    """注册表关闭时沿用旧版路径语义，workspace_id 为空串。"""
    configs: dict = {}
    client = _client(_deps(configs, registry_enabled=False))
    response = client.post(
        "/api/sessions",
        json={"thread_id": "t1", "workspace": "/tmp/legacy"},
    )
    assert response.status_code == 200
    assert response.json()["workspace"] == "/tmp/legacy"
    assert response.json()["workspace_id"] == ""
    assert configs[("alice", "t1")].workspace_id == ""


def test_registry_off_ignores_workspace_id() -> None:
    """注册表关闭时即使传了 workspace_id 也被忽略。"""
    configs: dict = {}
    client = _client(_deps(configs, registry_enabled=False))
    response = client.post(
        "/api/sessions",
        json={"thread_id": "t1", "workspace_id": WORKSPACE_ID},
    )
    assert response.status_code == 200
    assert response.json()["workspace_id"] == ""


def test_account_access_limit_clamps_new_session() -> None:
    """账号级权限上限会把新会话申请的 write_auto 收紧到 read_only。"""
    configs: dict = {}
    deps = _deps(
        configs,
        registry_enabled=False,
        access_limit=lambda _user: "read_only",
    )
    client = _client(deps)
    response = client.post(
        "/api/sessions",
        json={
            "thread_id": "limited",
            "workspace": "/tmp/legacy",
            "access_mode": "write_auto",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["access_mode"] == "read_only"
    assert configs[("alice", "limited")].access_mode == "read_only"
