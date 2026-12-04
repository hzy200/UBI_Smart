"""request id 上下文与 A2→A3 透传。

验证 `set_request_id` 设置的请求 id 会被写进出站请求头，且用完
`reset_request_id` 后能恢复成原来的（空）值，避免请求之间串号。
"""

from __future__ import annotations

from ubismart.agent_protocol import AgentContext
from ubismart.control.agent_client import HttpAgentClient
from ubismart.platform.request_context import (
    current_request_id,
    reset_request_id,
    set_request_id,
)


def test_agent_client_propagates_request_id() -> None:
    """出站头带上当前上下文的 request id；重置后上下文回到空串。"""
    client = HttpAgentClient("http://127.0.0.1:1", "internal-token")
    token = set_request_id("client-request-123456")
    try:
        headers = client._headers(AgentContext())
        assert headers["X-Request-ID"] == "client-request-123456"
    finally:
        reset_request_id(token)
    assert current_request_id() == ""
