"""认证路由的错误/降级分支与角色映射。"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from ubismart.config import Settings
from ubismart.control.mfa import MfaError
from ubismart.control.oidc import OidcError
from ubismart.web.auth import AuthConfig, AuthUser
from ubismart.web.dependencies import current_user
from ubismart.web.routes.auth import (
    AuthRouteDeps,
    _oidc_role,
    register_auth_routes,
)

ROW = {
    "id": "u1",
    "tenant": "default",
    "username": "alice",
    "email": "alice@example.com",
    "role": "member",
    "status": "active",
}


class _Accounts:
    """账户存储桩：可返回固定用户行，并按密码决定认证成败。"""
    def __init__(self) -> None:
        """初始化默认用户行与密码校验开关。"""
        self.row: dict[str, Any] | None = dict(ROW)
        self.password_ok = True

    def authenticate(self, username: str, password: str):
        """密码正确且开关打开时返回用户行，否则 None。"""
        return self.row if self.password_ok and password == "good" else None

    def get(self, user_id: str):
        """按 id 返回固定用户行。"""
        return self.row

    def get_by_username(self, username: str):
        """按用户名返回固定用户行。"""
        return self.row

    def get_by_email(self, email: str):
        """按邮箱返回固定用户行。"""
        return self.row

    def find_or_create_oidc(self, **kwargs):
        """OIDC 首次登录时返回固定用户行。"""
        return self.row


class _Sessions:
    """会话存储桩：记录创建与保留的 token，并可模拟清理失败。"""
    def __init__(self) -> None:
        """初始化各记录容器与失败开关。"""
        self.purge_fails = False
        self.created: list[str] = []
        self.kept: list[str] = []
        self.rows: list[dict[str, Any]] = []

    def purge_expired(self) -> None:
        """按开关决定是否抛出清理过期会话的异常。"""
        if self.purge_fails:
            raise RuntimeError("purge failed")

    def create(self, user_id: str) -> dict[str, str]:
        """记录用户并返回固定的 token 与 csrf。"""
        self.created.append(user_id)
        return {"token": "tok", "csrf": "csrf"}

    def revoke(self, token: str) -> None:
        """故意留空，测试无需真正吊销会话。"""
        pass

    def revoke_user(self, user_id: str) -> None:
        """记录被吊销的用户 id。"""
        self.kept.append(f"user:{user_id}")

    def list_for_user(self, user_id: str, *, current_token: str = ""):
        """记录当前 token 并返回预设会话列表。"""
        self.kept.append(current_token)
        return list(self.rows)

    def revoke_others(self, user_id: str, *, keep_token: str = "") -> int:
        """记录保留 token 并报告吊销了 2 个会话。"""
        self.kept.append(keep_token)
        return 2


class _Events:
    """认证事件桩：可模拟审计写入或失败计数读取异常。"""
    def __init__(self, fail: bool = False) -> None:
        """保存失败开关、计数开关与已记录行。"""
        self.fail = fail
        self.fail_count = False
        self.failures = 0
        self.rows: list[tuple] = []

    def record(self, *args, **kwargs) -> None:
        """按开关抛错或追加一条审计行。"""
        if self.fail:
            raise RuntimeError("audit down")
        self.rows.append(args)

    def recent_failures(self, username: str, *, window_s: int = 900) -> int:
        """按开关抛错，否则返回预设的失败次数。"""
        if self.fail_count:
            raise RuntimeError("event store down")
        return self.failures


class _Control:
    """控制面配额与用量桩，可模拟数据库故障。"""
    def __init__(self, fail: bool = False) -> None:
        """保存故障开关。"""
        self.fail = fail

    def get_quota(self, tenant: str, user: str) -> dict:
        """故障时抛错，否则返回固定配额。"""
        if self.fail:
            raise RuntimeError("db down")
        return {"daily_tokens": 10, "daily_cost_cny": 1.0, "enabled": True}

    def get_usage_day(self, tenant: str, user: str, day: str) -> dict:
        """故障时抛错，否则返回固定当日用量。"""
        if self.fail:
            raise RuntimeError("db down")
        return {"tokens": 5, "cost_usd": 0.1, "billed_usd": 0.1}

    def usage_report(self, *args, **kwargs) -> dict:
        """返回空的用量报表。"""
        return {"rows": [], "totals": {}}


class _OidcSettings:
    """OIDC 客户端所需的最小设置桩。"""
    redirect_uri = "https://app/callback"
    issuer = "https://idp.example"


class _OidcClient:
    """OIDC 客户端桩：可模拟发起或交换失败并返回固定 claims。"""
    def __init__(self) -> None:
        """初始化设置、失败开关与默认 claims。"""
        self.settings = _OidcSettings()
        self.start_error = False
        self.exchange_error = False
        self.claims: dict[str, Any] = {
            "sub": "subject-1",
            "preferred_username": "alice",
            "email": "alice@example.com",
        }

    def authorization_url(self, **_kwargs) -> str:
        """按开关抛错，否则返回固定的授权地址。"""
        if self.start_error:
            raise OidcError("discovery down")
        return "https://idp.example/authorize?state=s"

    def exchange_code(self, **_kwargs) -> dict:
        """按开关抛错，否则返回含 id_token 的字典。"""
        if self.exchange_error:
            raise OidcError("bad code")
        return {"id_token": "signed"}

    def verify_id_token(self, _token: str, *, nonce: str) -> dict:
        """忽略传入 token 返回预设 claims。"""
        return self.claims


class _States:
    """OIDC state 存储桩：返回固定的消耗结果与授权信息。"""
    def __init__(self) -> None:
        """初始化一次性消费结果。"""
        self.consumed: dict[str, Any] | None = {
            "code_verifier": "verifier",
            "redirect_uri": "https://app/callback",
            "nonce": "nonce",
            "return_to": "/",
        }

    def purge_expired(self) -> int:
        """返回 0，表示无需清理。"""
        return 0

    def create(self, **kwargs) -> dict[str, str]:
        """返回固定的 state、nonce 与 code challenge。"""
        return {"state": "s", "nonce": "n", "code_challenge": "c"}

    def consume(self, state: str):
        """返回预设的一次性 state 数据。"""
        return self.consumed


class _Mfa:
    """MFA 存储桩：控制状态、确认错误与验证成败。"""
    def __init__(self) -> None:
        """初始化状态数据、验证开关与确认错误。"""
        self.status_data = {"enabled": False, "recovery_codes": 0}
        self.ok = True
        self.confirm_error = ""
        self.disabled = False

    def status(self, user_id: str) -> dict:
        """返回预设的启用状态。"""
        return self.status_data

    def enroll(self, **kwargs) -> str:
        """返回固定的注册密钥。"""
        return "SECRET"

    def confirm(self, **kwargs) -> list[str]:
        """有配置错误时抛 MfaError，否则返回恢复码。"""
        if self.confirm_error:
            raise MfaError(self.confirm_error)
        return ["code-1"]

    def verify(self, **kwargs) -> bool:
        """返回验证开关值。"""
        return self.ok

    def verify_recovery(self, **kwargs) -> bool:
        """返回验证开关值。"""
        return self.ok

    def disable(self, user_id: str) -> None:
        """标记账号已停用 MFA。"""
        self.disabled = True


class _Challenges:
    """MFA 挑战存储桩：记录尝试次数与被删除的 token。"""
    def __init__(self) -> None:
        """初始化挑战行、尝试计数与删除记录。"""
        self.row: dict[str, Any] | None = None
        self.attempts = 0
        self.deleted: list[str] = []

    def create(self, user_id: str, *, ttl_s: int) -> str:
        """返回固定的 challenge token。"""
        return "mfa-token"

    def get(self, token: str):
        """返回预设的挑战行。"""
        return self.row

    def fail(self, token: str) -> int:
        """增加尝试计数并返回新值。"""
        self.attempts += 1
        return self.attempts

    def delete(self, token: str) -> None:
        """记录被删除的 token。"""
        self.deleted.append(token)


def _deps(**overrides) -> AuthRouteDeps:
    """构造带默认桩的路由依赖，允许测试覆盖字段。"""
    values: dict[str, Any] = {
        "settings": Settings(_env_file=None, web_accounts_enabled=True),
        "auth": AuthConfig(tokens={}, allow_anonymous_local=False),
        "accounts": _Accounts(),
        "sessions": _Sessions(),
        "control_store": _Control(),
        "rate_limit": lambda _user: None,
        "login_rate_limit": lambda _ip: None,
        "auth_events": _Events(),
    }
    values.update(overrides)
    return AuthRouteDeps(**values)


def _client(deps: AuthRouteDeps, *, user_id: str = "u1") -> TestClient:
    """组装 FastAPI 应用并覆盖当前用户依赖，返回测试客户端。"""
    app = FastAPI()
    register_auth_routes(app, deps)

    def _auth(request: Request):
        """覆盖依赖：写入会话 token 并返回固定用户。"""
        request.state.session_token = "current-token"
        return AuthUser(
            name="alice", user_id=user_id, tenant="default", role="member"
        )

    app.dependency_overrides[current_user] = _auth
    return TestClient(app, follow_redirects=False)


@pytest.mark.parametrize(
    ("settings", "claims", "expected"),
    [
        (
            Settings(
                _env_file=None,
                oidc_role_map='{"admins": "admin"}',
                oidc_role_claim="groups",
                oidc_default_role="nope",
            ),
            {},
            "member",
        ),
        (
            Settings(
                _env_file=None,
                oidc_role_map="{bad-json",
                oidc_role_claim="groups",
            ),
            {"groups": ["admins"]},
            "member",
        ),
        (
            Settings(
                _env_file=None,
                oidc_role_map="[1]",
                oidc_role_claim="groups",
            ),
            {"groups": ["admins"]},
            "member",
        ),
        (
            Settings(
                _env_file=None,
                oidc_role_map='{"admins": "admin"}',
                oidc_role_claim="groups",
            ),
            {},
            "member",
        ),
        (
            Settings(
                _env_file=None,
                oidc_role_map='{"admins": "admin"}',
                oidc_role_claim="groups",
            ),
            {"groups": "admins"},
            "admin",
        ),
        (
            Settings(
                _env_file=None,
                oidc_role_map='{"ops": "approver"}',
                oidc_role_claim="groups",
            ),
            {"groups": ["other"]},
            "member",
        ),
        (
            Settings(
                _env_file=None,
                oidc_role_map='{"aud": "auditor"}',
                oidc_role_claim="groups",
            ),
            {"groups": 3},
            "member",
        ),
    ],
)
def test_oidc_role_mapping(settings, claims, expected) -> None:
    """验证角色映射在多组畸形或缺省输入下都回退到默认角色。"""
    assert _oidc_role(claims, settings) == expected


def test_me_quota_degraded_paths() -> None:
    """控制面缺失或故障时，配额与用量接口降级为零值而非报错。"""
    client = _client(_deps(control_store=None))
    body = client.get("/api/me").json()
    assert body["quotas"]["daily_tokens"] == 0

    client = _client(_deps(control_store=_Control(fail=True)))
    body = client.get("/api/me").json()
    assert body["usage_today"]["tokens"] == 0

    client = _client(_deps(control_store=None))
    assert client.get("/api/me/usage?from=2026-10-01&to=2026-10-02").json() == {
        "rows": [],
        "totals": {},
    }


def test_login_errors_and_degraded_paths() -> None:
    """账户或 MFA 未配置返回 503，清理与审计失败不影响登录成功。"""
    client = _client(_deps(accounts=None))
    assert client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "good"},
    ).status_code == 503

    deps = _deps(mfa_enabled=True)
    client = _client(deps)
    response = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "good"},
    )
    assert response.status_code == 503

    deps = _deps()
    deps.sessions.purge_fails = True
    deps.auth_events.fail = True
    client = _client(deps)
    response = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "good"},
    )
    assert response.status_code == 200
    assert response.json()["user"]["username"] == "alice"


def test_login_locks_account_after_repeated_failures() -> None:
    """连续失败达阈值时返回 429，并带重试窗口与锁定码。"""
    events = _Events()
    events.failures = 10
    client = _client(_deps(auth_events=events))
    response = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "good"},
    )
    assert response.status_code == 429
    assert response.headers["retry-after"] == "900"
    assert response.json()["detail"]["code"] == "auth.login_locked"


def test_login_survives_failure_counter_error() -> None:
    """失败计数存储故障时登录仍成功，说明限流是尽力而为。"""
    events = _Events()
    events.fail_count = True
    client = _client(_deps(auth_events=events))
    response = client.post(
        "/api/auth/login",
        json={"username": "alice", "password": "good"},
    )
    assert response.status_code == 200


def test_session_endpoints_without_user_id() -> None:
    """无 user_id 时会话接口返回空结果，而非泄漏或报错。"""
    client = _client(_deps(), user_id="")
    assert client.get("/api/auth/sessions").json() == {"sessions": []}
    assert client.post(
        "/api/auth/sessions/revoke-others"
    ).json() == {"ok": True, "revoked": 0}
    assert client.get("/api/me/usage?from=2026-10-01&to=2026-10-02").json() == {
        "rows": [],
        "totals": {},
    }


def test_session_listing_and_revoke_others() -> None:
    """会话列表标记当前会话并保留当前 token，缺失存储返回 503。"""
    deps = _deps()
    deps.sessions.rows = [
        {"created_at": "a", "expires_at": "b", "current": True}
    ]
    client = _client(deps)
    listed = client.get("/api/auth/sessions")
    assert listed.status_code == 200
    assert listed.json()["sessions"][0]["current"] is True
    assert deps.sessions.kept[-1] == "current-token"

    revoked = client.post("/api/auth/sessions/revoke-others")
    assert revoked.status_code == 200
    assert revoked.json() == {"ok": True, "revoked": 2}
    assert deps.sessions.kept[-1] == "current-token"

    client = _client(_deps(sessions=None))
    assert client.get("/api/auth/sessions").status_code == 503
    assert client.post(
        "/api/auth/sessions/revoke-others"
    ).status_code == 503


def test_logout_ignores_audit_failure() -> None:
    """审计写入失败不应阻断登出。"""
    deps = _deps(auth_events=_Events(fail=True))
    client = _client(deps)
    assert client.post("/api/auth/logout").status_code == 200


def test_oidc_status_and_start_branches() -> None:
    """OIDC 未启用、限流、发现失败与正常发起分别返回对应状态。"""
    client = _client(_deps())
    assert client.get("/api/auth/oidc/status").json() == {"enabled": False}

    assert client.get("/api/auth/oidc/start").status_code == 503

    def limited(_ip: str) -> None:
        """模拟登录限流：直接抛出 429。"""
        raise HTTPException(status_code=429, detail="slow down")

    deps = _deps(
        oidc_enabled=True,
        oidc_client=_OidcClient(),
        oidc_states=_States(),
        login_rate_limit=limited,
    )
    client = _client(deps)
    assert client.get("/api/auth/oidc/start").status_code == 429

    client = _client(
        _deps(
            oidc_enabled=True,
            oidc_client=_OidcClient(),
            oidc_states=_States(),
        )
    )
    assert client.get("/api/auth/oidc/start").json() == {
        "authorization_url": "https://idp.example/authorize?state=s"
    }

    broken = _OidcClient()
    broken.start_error = True
    client = _client(
        _deps(
            oidc_enabled=True,
            oidc_client=broken,
            oidc_states=_States(),
        )
    )
    assert client.get("/api/auth/oidc/start").status_code == 503


def test_oidc_callback_errors() -> None:
    """回调对拒绝、缺参、未启用、交换失败、无 subject、无用户分别给出错误跳转。"""
    client = _client(_deps())
    denied = client.get(
        "/api/auth/oidc/callback", params={"error": "access_denied"}
    )
    assert denied.headers["location"] == "/?auth_error=oidc_denied"
    missing = client.get("/api/auth/oidc/callback")
    assert missing.headers["location"] == "/?auth_error=oidc_state"
    unavailable = client.get(
        "/api/auth/oidc/callback", params={"code": "c", "state": "s"}
    )
    assert unavailable.headers["location"] == "/?auth_error=oidc_unavailable"

    client = _client(
        _deps(
            oidc_enabled=True,
            oidc_client=_OidcClient(),
            oidc_states=_States(),
        )
    )
    ok = client.get(
        "/api/auth/oidc/callback", params={"code": "c", "state": "s"}
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/"

    broken = _OidcClient()
    broken.exchange_error = True
    client = _client(
        _deps(
            oidc_enabled=True,
            oidc_client=broken,
            oidc_states=_States(),
        )
    )
    failed = client.get(
        "/api/auth/oidc/callback", params={"code": "c", "state": "s"}
    )
    assert failed.headers["location"] == "/?auth_error=oidc_failed"

    no_subject = _OidcClient()
    no_subject.claims = {"preferred_username": "alice"}
    client = _client(
        _deps(
            oidc_enabled=True,
            oidc_client=no_subject,
            oidc_states=_States(),
        )
    )
    assert client.get(
        "/api/auth/oidc/callback", params={"code": "c", "state": "s"}
    ).headers["location"] == "/?auth_error=oidc_failed"

    no_user = _deps(
        oidc_enabled=True,
        oidc_client=_OidcClient(),
        oidc_states=_States(),
    )
    no_user.accounts.row = None
    client = _client(no_user)
    assert client.get(
        "/api/auth/oidc/callback", params={"code": "c", "state": "s"}
    ).headers["location"] == "/?auth_error=oidc_no_user"


def test_mfa_verify_branches() -> None:
    """MFA 验证覆盖未启用、无挑战、次数超限、用户缺失、失败与成功。"""
    client = _client(_deps())
    assert client.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": "t", "code": "123456"},
    ).status_code == 503

    challenges = _Challenges()
    deps = _deps(
        mfa_enabled=True,
        mfa_store=_Mfa(),
        mfa_challenges=challenges,
    )
    client = _client(deps)
    assert client.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": "t", "code": "123456"},
    ).status_code == 401

    challenges.row = {"user_id": "u1", "attempts": 5}
    assert client.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": "t", "code": "123456"},
    ).status_code == 429
    assert challenges.deleted == ["t"]

    challenges.row = {"user_id": "u1", "attempts": 0}
    deps.accounts.row = None
    assert client.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": "t", "code": "123456"},
    ).status_code == 401

    deps.accounts.row = dict(ROW)
    deps.mfa_store.ok = False
    assert client.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": "t", "code": "recovery-code"},
    ).status_code == 401

    challenges.attempts = 4
    assert client.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": "t", "code": "recovery-code"},
    ).status_code == 429

    challenges.attempts = 0
    deps.mfa_store.ok = True
    response = client.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": "t", "code": "123456"},
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_mfa_status_enabled_and_oidc_return_to_fallback() -> None:
    """MFA 状态透传，且不安全的 return_to 被回退到根路径。"""
    mfa = _Mfa()
    mfa.status_data = {"enabled": True, "recovery_codes": 3}
    client = _client(_deps(mfa_store=mfa))
    assert client.get("/api/auth/mfa/status").json() == {
        "enabled": True,
        "recovery_codes": 3,
    }

    states = _States()
    states.consumed["return_to"] = "//evil.example"
    client = _client(
        _deps(
            oidc_enabled=True,
            oidc_client=_OidcClient(),
            oidc_states=states,
        )
    )
    response = client.get(
        "/api/auth/oidc/callback", params={"code": "c", "state": "s"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_mfa_status_enroll_confirm_disable_branches() -> None:
    """MFA 未配置 503，以及注册口令错误、确认失败、停用各分支。"""
    client = _client(_deps())
    assert client.get("/api/auth/mfa/status").json() == {
        "enabled": False,
        "recovery_codes": 0,
    }
    assert client.post(
        "/api/auth/mfa/enroll", json={"password": "good"}
    ).status_code == 503
    assert client.post(
        "/api/auth/mfa/confirm", json={"code": "123456"}
    ).status_code == 503
    assert client.post(
        "/api/auth/mfa/disable",
        json={"password": "good", "code": "123456"},
    ).status_code == 503

    mfa = _Mfa()
    deps = _deps(mfa_enabled=True, mfa_store=mfa, mfa_challenges=_Challenges())
    client = _client(deps)
    assert client.post(
        "/api/auth/mfa/enroll", json={"password": "bad"}
    ).status_code == 403
    enrollment = client.post(
        "/api/auth/mfa/enroll", json={"password": "good"}
    )
    assert enrollment.status_code == 200
    assert enrollment.json()["secret"] == "SECRET"

    mfa.confirm_error = "验证码不正确"
    assert client.post(
        "/api/auth/mfa/confirm", json={"code": "000000"}
    ).status_code == 400

    assert client.post(
        "/api/auth/mfa/disable",
        json={"password": "bad", "code": "123456"},
    ).status_code == 403
    mfa.ok = False
    assert client.post(
        "/api/auth/mfa/disable",
        json={"password": "good", "code": "123456"},
    ).status_code == 401
    mfa.ok = True
    assert client.post(
        "/api/auth/mfa/disable",
        json={"password": "good", "code": "123456"},
    ).status_code == 200
    assert mfa.disabled is True


class _Resets:
    """密码重置存储桩：记录请求并可模拟 token 校验失败。"""
    def __init__(self) -> None:
        """初始化创建记录与校验开关。"""
        self.created: list[str] = []
        self.validate = True

    def create(self, user_id: str) -> str:
        """记录用户并返回固定重置 token。"""
        self.created.append(user_id)
        return "reset-token"

    def consume(self, token: str, new_password: str):
        """校验通过时返回用户 id，否则 None。"""
        if self.validate and token == "reset-token":
            return "u1"
        return None


def test_password_reset_request_and_confirm(monkeypatch) -> None:
    """重置请求对未知账号仍返回 ok 且不发 token，确认后吊销会话。"""
    import ubismart.web.routes.auth as auth_routes

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        auth_routes,
        "send_password_reset",
        lambda _settings, email, value: sent.append((email, value)) or True,
    )
    resets = _Resets()
    deps = _deps(
        password_resets=resets,
        settings=Settings(
            _env_file=None,
            web_accounts_enabled=True,
            web_public_url="https://app.example",
        ),
    )
    client = _client(deps)
    response = client.post(
        "/api/auth/password-reset/request",
        json={"identifier": "alice@example.com"},
    )
    assert response.status_code == 200
    assert resets.created == ["u1"]
    assert sent and sent[0][0] == "alice@example.com"
    assert "reset_token=" in sent[0][1]

    # 未知账号也返回同样的 200，不创建 token。
    deps.accounts.row = None
    assert client.post(
        "/api/auth/password-reset/request",
        json={"identifier": "ghost"},
    ).json() == {"ok": True}
    assert resets.created == ["u1"]

    confirmed = client.post(
        "/api/auth/password-reset/confirm",
        json={"token": "reset-token", "new_password": "new-password-123"},
    )
    assert confirmed.status_code == 200
    assert "user:u1" in deps.sessions.kept

    bad = client.post(
        "/api/auth/password-reset/confirm",
        json={"token": "bad", "new_password": "new-password-123"},
    )
    assert bad.status_code == 400


def test_password_reset_disabled() -> None:
    """未启用密码重置时请求仍返回 ok，确认返回 503。"""
    client = _client(_deps(password_resets=None))
    assert client.post(
        "/api/auth/password-reset/request",
        json={"identifier": "alice"},
    ).json() == {"ok": True}
    assert client.post(
        "/api/auth/password-reset/confirm",
        json={"token": "x", "new_password": "new-password-123"},
    ).status_code == 503


def test_mfa_verify_locks_account_after_repeated_failures() -> None:
    """恢复码/TOTP 连续失败与密码失败共用账号锁定计数。"""
    challenges = _Challenges()
    challenges.row = {"user_id": "u1", "attempts": 0}
    events = _Events()
    events.failures = 10
    client = _client(
        _deps(
            mfa_enabled=True,
            mfa_store=_Mfa(),
            mfa_challenges=challenges,
            auth_events=events,
        )
    )

    response = client.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": "t", "code": "recovery-code"},
    )

    assert response.status_code == 429
    assert response.json()["detail"]["code"] == "auth.login_locked"
    assert challenges.row is not None
