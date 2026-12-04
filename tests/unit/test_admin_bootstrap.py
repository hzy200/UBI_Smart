"""冷启动首账号：只此一次，且不把控制面 store 句柄交给 CLI。

TD-032 的实质不是"CLI 不该 import control"，而是"CLI 手里不该有能改任意账号
的句柄"。`control/bootstrap.py` 把能力收窄成"租户下一条账号都没有时才允许
创建"，这里把三个分支钉住。
"""

from __future__ import annotations

import pytest

from ubismart.config import Settings
from ubismart.control import bootstrap
from ubismart.control.accounts import AccountError


class _Store:
    """ControlStore 的桩：只记录构造参数与是否被关闭，不连真实数据库。"""

    def __init__(self, url: str, *, auto_create: bool = False) -> None:
        """记录构造参数并初始化关闭标记。"""
        self.url = url
        self.auto_create = auto_create
        self.engine = object()
        self.closed = False

    def close(self) -> None:
        """标记 store 已关闭。"""
        self.closed = True


class _Users:
    """UserStore 的桩：记录 list/create 调用，默认返回空账号列表。"""

    def __init__(self, engine: object, *, tenant: str = "default") -> None:
        """保存 engine 与租户并初始化调用记录。"""
        self.engine = engine
        self.tenant = tenant
        self.calls: list[tuple] = []

    def list(self, tenant: str | None = None) -> list[dict]:
        """记录列表调用并返回空账号列表。"""
        self.calls.append(("list", tenant))
        return []

    def create(self, username, password, **kwargs):  # noqa: ANN001, ANN003
        """记录创建调用并返回账号行。"""
        self.calls.append(("create", username, kwargs.get("tenant")))
        return {"username": username, "role": kwargs.get("role", "member")}


def _settings(**overrides) -> Settings:
    """构造指向临时控制库的配置，可覆盖字段。"""
    values = {
        "control_db_url": "sqlite:///control.db",
        "web_account_tenant": "acme",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _patch(monkeypatch, *, existing: list[dict]) -> dict:
    """替换 bootstrap 的 store 工厂，并记录创建出的实例。"""
    made: dict = {}

    class Store(_Store):
        """记录被创建 store 实例的桩。"""

        def __init__(self, url, *, auto_create=False):  # noqa: ANN001
            """登记实例供断言。"""
            super().__init__(url, auto_create=auto_create)
            made["store"] = self

    class Users(_Users):
        """返回预设账号列表并记录创建调用的桩。"""

        def list(self, tenant=None):  # noqa: ANN001
            """优先返回预设账号列表。"""
            super().list(tenant)
            return existing

        def create(self, username, password, **kwargs):  # noqa: ANN001, ANN003
            """登记 users 实例后走真实创建逻辑。"""
            made["users"] = self
            return super().create(username, password, **kwargs)

    monkeypatch.setattr(bootstrap, "ControlStore", Store)
    monkeypatch.setattr(bootstrap, "UserStore", Users)
    return made


def test_requires_a_control_db_url() -> None:
    """缺少控制面 DB URL 时直接报错并提示对应环境变量，而不是静默建本地库。"""
    with pytest.raises(AccountError) as excinfo:
        bootstrap.create_first_admin(
            _settings(control_db_url=""), "alice", "hunter2hunter2"
        )
    assert "AGENT_CONTROL_DB_URL" in str(excinfo.value)


def test_refuses_once_any_account_exists(monkeypatch) -> None:
    """引导命令不能变成"日常加人"的后门。"""
    made = _patch(monkeypatch, existing=[{"username": "bob"}])

    with pytest.raises(AccountError) as excinfo:
        bootstrap.create_first_admin(
            _settings(), "alice", "hunter2hunter2"
        )

    assert "/api/admin/users" in str(excinfo.value)
    assert made["store"].closed is True  # 失败路径也要关连接


def test_creates_the_first_account(monkeypatch) -> None:
    """租户下无账号时创建首账号，使用配置的租户名，并在结束时关闭 store。"""
    made = _patch(monkeypatch, existing=[])

    row = bootstrap.create_first_admin(
        _settings(), "alice", "hunter2hunter2", email="a@example.com", role="owner"
    )

    assert row == {"username": "alice", "role": "owner"}
    assert made["store"].closed is True
    assert ("create", "alice", "acme") in made["users"].calls
