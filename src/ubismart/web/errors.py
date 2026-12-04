"""统一错误协议（application/problem+json）与 request id。"""

from __future__ import annotations

import re
import uuid
from http import HTTPStatus
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from ubismart.platform.request_context import REQUEST_ID_HEADER, current_request_id

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")

_STATUS_CODES: dict[int, str] = {
    400: "request.invalid",
    401: "auth.required",
    403: "auth.forbidden",
    404: "request.not_found",
    405: "request.method_not_allowed",
    408: "request.timeout",
    409: "request.conflict",
    411: "request.length_required",
    413: "request.too_large",
    415: "request.unsupported_media",
    422: "request.invalid",
    425: "request.too_early",
    426: "version.frontend_too_old",
    429: "rate.limited",
    500: "server.error",
    502: "gateway.error",
    503: "server.unavailable",
    504: "gateway.timeout",
}

_RETRYABLE = {408, 425, 429, 500, 502, 503, 504}


def ensure_request_id(value: str | None) -> str:
    """返回传入的合法 request id，否则生成新的十六进制 id。

    只接受 `[A-Za-z0-9._:-]{8,128}` 的输入；上游（边缘/代理）注入的非法
    值被视为不可信，替换为新 id，避免污染日志与请求关联。
    """
    text = str(value or "").strip()
    if text and _REQUEST_ID_RE.match(text):
        return text
    return uuid.uuid4().hex


def request_id_from_scope(scope: dict[str, Any]) -> str:
    """从 ASGI scope 的 state 或 contextvar 取当前 request id。"""
    state = scope.get("state") or {}
    return str(state.get("request_id") or current_request_id() or "")


def status_error_code(status_code: int) -> str:
    """把 HTTP 状态码映射成稳定的业务错误码；未知状态码收敛为 `server.error`。"""
    return _STATUS_CODES.get(int(status_code), "server.error")


def is_retryable_status(status_code: int) -> bool:
    """判断该状态码是否建议客户端重试（凭据错误、冲突等不重试）。"""
    return int(status_code) in _RETRYABLE


def problem_response(
    *,
    status_code: int,
    code: str | None = None,
    detail: Any = "",
    details: dict[str, Any] | None = None,
    retryable: bool | None = None,
    headers: dict[str, str] | None = None,
    instance: str = "",
    request_id: str = "",
) -> JSONResponse:
    """构造一个 `application/problem+json` 响应（RFC 7807 风格）。

    统一错误体会同时带稳定 `code`、`request_id` 与 `retryable`，前端只依赖
    `code` 而不解析 `detail` 文案；`request_id` 同时写入响应头，便于与服务端
    日志关联。`detail` 允许是任意可 JSON 编码的对象（会经 jsonable_encoder）。

    参数:
        status_code: HTTP 状态码。
        code: 覆盖默认业务码；为空则按状态码查表。
        detail: 人类可读描述，字符串原样，其它类型序列化。
        details: 附加结构化信息（如上限/已收到字节数）。
        retryable: 显式覆盖可重试判定；None 时按状态码推断。
        headers: 额外响应头；会补入 `X-Request-ID`。
        instance: 对应请求路径。
        request_id: 指定 request id；为空时取当前上下文或新生成。
    返回:
        `application/problem+json` 的 JSONResponse。
    """
    resolved_code = code or status_error_code(status_code)
    try:
        title = HTTPStatus(status_code).phrase
    except ValueError:
        title = "Error"
    rid = request_id or current_request_id() or ensure_request_id(None)
    payload: dict[str, Any] = {
        "type": f"urn:codingagent:error:{resolved_code}",
        "title": title,
        "status": int(status_code),
        "code": resolved_code,
        "detail": detail if isinstance(detail, str) else jsonable_encoder(detail),
        "instance": instance,
        "request_id": rid,
        "retryable": (
            is_retryable_status(status_code)
            if retryable is None
            else bool(retryable)
        ),
    }
    if details:
        payload["details"] = jsonable_encoder(details)
    response_headers = dict(headers or {})
    response_headers.setdefault(REQUEST_ID_HEADER, rid)
    return JSONResponse(
        payload,
        status_code=int(status_code),
        headers=response_headers,
        media_type="application/problem+json",
    )
