"""请求级上下文（当前只放 request id）。

放在顶层而不是 web/，是因为 A2 的控制面客户端（control/）也需要把
request id 传给 A3，不能反向依赖 web 层。
"""

from __future__ import annotations

from contextvars import ContextVar, Token

# A2→A3 透传请求 id 的标准 HTTP 头；日志与 tracing 按它关联两侧。
REQUEST_ID_HEADER = "X-Request-ID"

_request_id: ContextVar[str] = ContextVar("ubismart_request_id", default="")


def current_request_id() -> str:
    """返回当前上下文的请求 id；未设置时为空串。"""
    return _request_id.get()


def set_request_id(value: str) -> Token[str]:
    """设置请求 id 并返回 token，供 `reset_request_id` 还原。"""
    return _request_id.set(value)


def reset_request_id(token: Token[str]) -> None:
    """用 `set_request_id` 返回的 token 还原上一个 id，避免请求间串号。"""
    _request_id.reset(token)
