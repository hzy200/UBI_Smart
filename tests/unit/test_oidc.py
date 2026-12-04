"""RFC-0004：OIDC PKCE、discovery/JWKS 验签与 state 一次性。"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ubismart.config import Settings
from ubismart.control.accounts import SessionStore, UserStore
from ubismart.control.oidc import (
    OidcClient,
    OidcError,
    OidcSettings,
    OidcStateStore,
)
from ubismart.control.store import ControlStore
from ubismart.web.auth import AuthConfig
from ubismart.web.routes.auth import AuthRouteDeps, register_auth_routes

ISSUER = "https://idp.example"
CLIENT_ID = "coding-agent"
KID = "key-1"


def _b64(data: bytes) -> str:
    """做无填充的 base64url 编码。"""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _jwt(claims: dict, key: rsa.RSAPrivateKey, *, kid: str = KID) -> str:
    """用给定私钥签发 RS256 JWT。"""
    header = {"alg": "RS256", "kid": kid, "typ": "JWT"}
    head = _b64(json.dumps(header).encode())
    payload = _b64(json.dumps(claims).encode())
    signing = f"{head}.{payload}".encode("ascii")
    signature = key.sign(signing, padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{payload}.{_b64(signature)}"


def _jwks(key: rsa.RSAPrivateKey) -> dict:
    """从 RSA 公钥生成 JWKS 文档。"""
    numbers = key.public_key().public_numbers()
    return {
        "keys": [
            {
                "kty": "RSA",
                "kid": KID,
                "use": "sig",
                "alg": "RS256",
                "n": _b64(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
                "e": _b64(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")),
            }
        ]
    }


def _client(key: rsa.RSAPrivateKey) -> OidcClient:
    """构造指向 mock discovery 与 JWKS 的 OIDC 客户端。"""
    def handler(request: httpx.Request) -> httpx.Response:
        """按路径返回 discovery 或 JWKS 文档。"""
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "jwks_uri": f"{ISSUER}/jwks",
                },
            )
        if request.url.path == "/jwks":
            return httpx.Response(200, json=_jwks(key))
        raise AssertionError(f"unexpected URL: {request.url}")

    settings = OidcSettings(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret="",
        redirect_uri="https://app.example/api/auth/oidc/callback",
    )
    return OidcClient(settings, transport=httpx.MockTransport(handler))


def _claims(**overrides: object) -> dict:
    """构造合法的 ID token claims，并允许覆盖字段。"""
    now = int(time.time())
    data = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "user-1",
        "email": "alice@example.com",
        "preferred_username": "alice",
        "nonce": "nonce-1",
        "iat": now,
        "exp": now + 300,
    }
    data.update(overrides)
    return data


def test_authorization_url_uses_pkce_and_nonce() -> None:
    """授权 URL 必须带 PKCE(S256)、state 与 nonce 等防重放参数。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    url = _client(key).authorization_url(
        state="s1", nonce="n1", code_challenge="challenge"
    )
    assert url.startswith(f"{ISSUER}/authorize?")
    assert "response_type=code" in url
    assert "code_challenge=challenge" in url
    assert "code_challenge_method=S256" in url
    assert "state=s1" in url
    assert "nonce=n1" in url


def test_valid_id_token_is_verified() -> None:
    """合法签名与声明通过的 ID token 返回其 claims。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = _jwt(_claims(), key)
    claims = _client(key).verify_id_token(token, nonce="nonce-1")
    assert claims["sub"] == "user-1"


@pytest.mark.parametrize(
    "overrides",
    [
        {"nonce": "wrong"},
        {"exp": int(time.time()) - 3600},
        {"aud": "other-client"},
        {"iss": "https://evil.example"},
    ],
)
def test_bad_claims_are_rejected(overrides: dict) -> None:
    """nonce 不符、过期、受众或签发方不对都应验签失败。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = _jwt(_claims(**overrides), key)
    with pytest.raises(OidcError):
        _client(key).verify_id_token(token, nonce="nonce-1")


def test_bad_signature_is_rejected() -> None:
    """用其他私钥签发的 token 不能通过 JWKS 公钥验签。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = _jwt(_claims(), other)
    with pytest.raises(OidcError):
        _client(key).verify_id_token(token, nonce="nonce-1")


def test_exchange_code_posts_pkce_fields() -> None:
    """换取 token 的请求体携带授权码、code_verifier 与 client_id 等字段。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        """记录 token 请求字段并返回签名 token。"""
        if request.url.path.endswith("/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "jwks_uri": f"{ISSUER}/jwks",
                },
            )
        if request.url.path == "/jwks":
            return httpx.Response(200, json=_jwks(key))
        if request.url.path == "/token":
            seen.update(
                dict(httpx.QueryParams(request.content.decode()))
            )
            return httpx.Response(
                200, json={"id_token": "signed", "access_token": "a"}
            )
        raise AssertionError(request.url)

    settings = OidcSettings(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret="",
        redirect_uri="https://app/callback",
    )
    client = OidcClient(settings, transport=httpx.MockTransport(handler))
    token = client.exchange_code(
        code="code-1",
        code_verifier="verifier-1",
        redirect_uri="https://app/callback",
    )
    assert token["access_token"] == "a"
    assert seen["grant_type"] == "authorization_code"
    assert seen["code"] == "code-1"
    assert seen["code_verifier"] == "verifier-1"
    assert seen["client_id"] == CLIENT_ID


def test_discovery_rejects_non_https_endpoint() -> None:
    """discovery 文档里的端点必须走 https，明文 http 直接拒绝。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        """返回带明文 token endpoint 的 discovery 文档。"""
        return httpx.Response(
            200,
            json={
                "issuer": ISSUER,
                "authorization_endpoint": f"{ISSUER}/authorize",
                "token_endpoint": "http://idp.example/token",
                "jwks_uri": f"{ISSUER}/jwks",
            },
        )

    client = OidcClient(
        OidcSettings(
            issuer=ISSUER,
            client_id=CLIENT_ID,
            client_secret="",
            redirect_uri="https://app/callback",
        ),
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(OidcError):
        client.discover()


def test_state_is_one_time_and_expires(tmp_path: Path, monkeypatch) -> None:
    """state 只能消费一次，且超过 TTL 后失效。"""
    store = ControlStore(f"sqlite:///{tmp_path / 'control.db'}")
    states = OidcStateStore(store.engine)
    created = states.create(
        tenant="default",
        redirect_uri="https://app/callback",
        ttl_s=600,
    )
    consumed = states.consume(created["state"])
    assert consumed is not None
    assert consumed["nonce"] == created["nonce"]
    assert consumed["code_verifier"] == created["code_verifier"]
    assert states.consume(created["state"]) is None

    created = states.create(
        tenant="default",
        redirect_uri="https://app/callback",
        ttl_s=600,
    )
    import ubismart.control.oidc as oidc_module

    original = time.time()
    monkeypatch.setattr(
        oidc_module.time, "time", lambda: original + 3600
    )
    assert states.consume(created["state"]) is None
    store.close()


def test_callback_creates_session_and_state_is_single_use(
    tmp_path: Path,
) -> None:
    """回调成功建立本地会话；同一 state 二次回调被拒并带错误跳转。"""
    store = ControlStore(f"sqlite:///{tmp_path / 'control.db'}")
    accounts = UserStore(store.engine, tenant="default")
    sessions = SessionStore(store.engine, ttl_s=3600)
    states = OidcStateStore(store.engine)
    settings = Settings(
        _env_file=None,
        web_accounts_enabled=True,
        web_account_tenant="default",
        oidc_issuer=ISSUER,
        oidc_client_id=CLIENT_ID,
        oidc_redirect_uri="https://app.example/callback",
        secret_master_key="",
    )

    class _FakeClient:
        """回调测试用的 OIDC 客户端桩。"""
        settings = SimpleNamespace(
            redirect_uri="https://app.example/callback",
            issuer=ISSUER,
        )

        def exchange_code(self, **_kwargs):  # noqa: ANN003
            """返回带 id_token 的固定 token 响应。"""
            return {"id_token": "signed"}

        def verify_id_token(self, _token, *, nonce):  # noqa: ANN001
            """断言 nonce 存在并返回固定用户 claims。"""
            assert nonce
            return {
                "sub": "subject-1",
                "preferred_username": "alice",
                "email": "alice@example.com",
            }

    created = states.create(
        tenant="default",
        redirect_uri="https://app.example/callback",
    )
    app = FastAPI()
    register_auth_routes(
        app,
        AuthRouteDeps(
            settings=settings,
            auth=AuthConfig(tokens={}, allow_anonymous_local=False),
            accounts=accounts,
            sessions=sessions,
            control_store=store,
            rate_limit=lambda _user: None,
            login_rate_limit=lambda _ip: None,
            oidc_client=_FakeClient(),
            oidc_states=states,
            oidc_enabled=True,
        ),
    )
    client = TestClient(app, follow_redirects=False)
    response = client.get(
        "/api/auth/oidc/callback",
        params={"code": "code-1", "state": created["state"]},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert "ca_session" in response.cookies
    row = accounts.get_by_username("alice")
    assert row is not None

    again = client.get(
        "/api/auth/oidc/callback",
        params={"code": "code-1", "state": created["state"]},
    )
    assert again.status_code == 303
    assert again.headers["location"] == "/?auth_error=oidc_state"
    store.close()
