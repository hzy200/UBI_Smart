"""`create_app` 的错误处理装配：把内部异常翻译成统一的 problem+json。

从 `web/app.py` 拆出，只做职责归类，行为未改动。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from ubismart.web.errors import (
    is_retryable_status,
    problem_response,
    status_error_code,
)

_LOG = logging.getLogger(__name__)


def _request_id(request: Request) -> str:
    """取请求上下文里的 request_id，缺失时返回空串。"""
    return str(getattr(request.state, "request_id", "") or "")


async def _http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """把 `HTTPException` 翻译成 problem+json。

    路由层用 `detail={"code":..., "message":...}` 携带业务码；这里提取业务码、
    消息与其余字段作为 details，使动态抛出的异常也符合统一错误契约。
    """
    raw = exc.detail
    code = status_error_code(exc.status_code)
    message = ""
    details: dict[str, Any] | None = None
    if isinstance(raw, dict):
        code = str(raw.get("code") or code)
        message = str(raw.get("message") or raw.get("detail") or "")
        details = {
            key: value
            for key, value in raw.items()
            if key not in {"code", "message"}
        }
    else:
        message = str(raw or "")
    return problem_response(
        status_code=exc.status_code,
        code=code,
        detail=message,
        details=details,
        retryable=is_retryable_status(exc.status_code),
        headers=exc.headers,
        instance=request.url.path,
        request_id=_request_id(request),
    )


async def _validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """把请求参数校验失败统一为 422 `request.invalid`，并附字段错误列表。"""
    return problem_response(
        status_code=422,
        code="request.invalid",
        detail="请求参数不合法",
        details={"errors": jsonable_encoder(exc.errors())},
        instance=request.url.path,
        request_id=_request_id(request),
    )


async def _unhandled_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """兜底未处理异常：服务端记完整栈，客户端只看到 500 与 request id。

    绝不把异常文本回传给客户端，避免泄露内部路径/配置细节。
    """
    request_id = _request_id(request)
    _LOG.exception(
        "未处理异常 request_id=%s path=%s", request_id, request.url.path
    )
    return problem_response(
        status_code=500,
        code="server.error",
        detail="服务器内部错误",
        instance=request.url.path,
        request_id=request_id,
    )


def install_exception_handlers(app: FastAPI) -> None:
    """注册 HTTP/参数校验/未处理异常三类处理器，统一输出 problem+json。"""
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _validation_exception_handler)
    app.add_exception_handler(Exception, _unhandled_exception_handler)
