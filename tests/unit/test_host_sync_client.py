"""A2L RPC 超时：目录选择是人工操作，不能用普通 30 秒超时。"""

from __future__ import annotations

from ubismart.host_broker.protocol import GRANT_REQUIRED, Frame
from ubismart.host_broker.sync_client import (
    INTERACTIVE_TIMEOUT_S,
    GrantCache,
    call_with_grant,
)


class _Client:
    """记录每次 RPC 的请求超时，用来断言不同 kind 的超时策略。"""

    def __init__(self) -> None:
        """初始化超时记录列表。"""
        self.timeouts: list[float] = []

    def request(self, _kind, **kwargs):
        """记录本次请求超时并返回成功响应帧。"""
        self.timeouts.append(float(kwargs["timeout"]))
        return Frame(type="response", data={"ok": True})


def _call(kind: str) -> tuple[list[float], list[float], dict]:
    """用假 client/run 驱动一次 `call_with_grant`，返回请求与运行超时。"""
    client = _Client()
    run_timeouts: list[float] = []

    def run(coro, *, timeout=None):
        """记录外层运行超时并原样返回协程结果。"""
        run_timeouts.append(float(timeout or 0))
        return coro

    result = call_with_grant(
        run,
        client,  # type: ignore[arg-type]
        kind=kind,
        workspace={},
        payload={},
        grant_id="",
        client_id="a2l",
        request_timeout_s=30.0,
    )
    return client.timeouts, run_timeouts, result


def test_workspace_register_has_interactive_timeout() -> None:
    """目录选择是人工操作：工作区注册用交互式长超时，外层 run 等待更长。"""
    request_timeouts, run_timeouts, result = _call("host.workspace.register")
    assert result == {"ok": True}
    assert request_timeouts[0] >= INTERACTIVE_TIMEOUT_S
    assert run_timeouts[0] > request_timeouts[0]


def test_normal_ops_keep_short_timeout() -> None:
    """普通 RPC 保持短超时（30s），run 比 request 略长以容纳开销。"""
    request_timeouts, run_timeouts, _ = _call("host.read_text")
    assert request_timeouts == [30.0]
    assert run_timeouts == [35.0]


class _GrantClient:
    """首次请求回 GRANT_REQUIRED，申请到 grant 后带 g1 才能成功。"""

    def __init__(self) -> None:
        """初始化授权 id 记录与申请计数。"""
        self.grant_ids: list[str] = []
        self.grant_requests = 0

    def request(self, _kind, **kwargs):
        """无 grant 时回 GRANT_REQUIRED，带 g1 时返回成功响应。"""
        grant_id = str(kwargs.get("grant_id") or "")
        self.grant_ids.append(grant_id)
        if grant_id == "g1":
            return Frame(type="response", data={"ok": True})
        return Frame(
            type="response",
            error_code=GRANT_REQUIRED,
            data={
                "scope": [r"C:\ws"],
                "verbs": ["read"],
                "ttl_s": 1800,
            },
        )

    def request_grant(self, **_kwargs):
        """发放 g1 授权并累计申请次数。"""
        self.grant_requests += 1
        return Frame(type="grant.granted", grant_id="g1", payload={})


def test_grant_is_cached_for_workspace() -> None:
    """同一工作区的授权被缓存，第二次调用直接复用而不重复申请。"""
    client = _GrantClient()
    grants = GrantCache()

    def run(value, *, timeout=None):
        """同步运行桩：原样返回传入值。"""
        return value

    def call() -> dict:
        """以固定工作区/载荷驱动一次 call_with_grant。"""
        return call_with_grant(
            run,
            client,  # type: ignore[arg-type]
            kind="host.read_text",
            workspace={"workspace_id": "ws-1"},
            payload={"path": "a.txt"},
            grant_id="",
            client_id="a2l",
            request_timeout_s=30.0,
            grants=grants,
        )

    assert call() == {"ok": True}
    assert client.grant_requests == 1
    assert call() == {"ok": True}
    # 第二次直接用缓存 grant，不再请求本地授权。
    assert client.grant_requests == 1
    assert client.grant_ids == ["", "g1", "g1"]
