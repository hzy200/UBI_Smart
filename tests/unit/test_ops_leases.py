"""M4：租约强制释放与维护端点。"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import current_user
from ubismart.web.routes.ops import OpsDeps, register_ops_routes


class _Leases:
    """记录强制释放调用的租约桩，用于断言用户作用域键。"""

    def __init__(self) -> None:
        """初始化强制释放记录。"""
        self.released: list[str] = []

    def force_release(self, key: str) -> bool:
        """记录被强制释放的键并返回成功。"""
        self.released.append(key)
        return True

    def purge_expired(self) -> int:
        """返回固定回收条数。"""
        return 2


class _Idem:
    """幂等表桩：purge 返回固定条数以核对汇总。"""

    def purge_expired(self) -> int:
        """返回固定回收条数以核对汇总。"""
        return 3


async def _noop(*_args, **_kwargs) -> None:
    """异步空操作，供 sweep 等回调占位。"""
    return None


def _client(leases: _Leases, idem: _Idem) -> TestClient:
    """注册运维路由并注入认证用户，返回测试客户端。"""
    app = FastAPI()
    register_ops_routes(
        app,
        OpsDeps(
            tenant=lambda _user: None,
            sweep_expired=_noop,
            load_configs=lambda *_a: None,
            config_for=lambda *_a, **_k: None,
            deleted_sessions=set(),
            agent_client=None,
            agent_json=_noop,
            ops_runtime=lambda *_a: None,
            rate_limit=lambda _user: None,
            get_entry=lambda *_a: None,
            control_store=None,
            run_leases=leases,
            idempotency=idem,
        ),
    )
    app.dependency_overrides[current_user] = lambda: AuthUser(
        name="alice"
    )
    return TestClient(app)


def test_force_release_uses_user_scoped_key() -> None:
    """维护端点释放租约时拼上当前用户前缀，不能只按裸 thread id 释放。"""
    leases = _Leases()
    client = _client(leases, _Idem())
    response = client.post("/api/ops/leases/t1/release")
    assert response.status_code == 200
    assert response.json() == {"released": True}
    assert leases.released == ["alice:t1"]


def test_purge_reports_counts() -> None:
    """清理端点把租约与幂等表的回收条数分别汇总返回。"""
    client = _client(_Leases(), _Idem())
    response = client.post("/api/ops/maintenance/purge")
    assert response.status_code == 200
    assert response.json() == {"leases": 2, "idempotency": 3}
