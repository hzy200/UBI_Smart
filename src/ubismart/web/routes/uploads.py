"""会话上传路由：配额检查、落盘与元数据。

上传写入会话工作区的 `.agent/uploads/<thread>`，**不自动执行/解压**，也不
授予模型修改源码的权限。三重限额分别校验：单文件（`web_max_upload_bytes`）、
单次文件数（`web_max_upload_files`）、工作区跨会话累计（
`web_max_upload_total_bytes`），超限返回 413 带稳定 code。
带 `Idempotency-Key` 时同请求重试返回同一结果，不重复落盘。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from pydantic import BaseModel, Field

from ubismart.config import Settings
from ubismart.control.idempotency import IdempotencyInFlight
from ubismart.identity.tenancy import WebTenant
from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import UserDep
from ubismart.web.validation import check_thread_id


class UploadDeleteRequest(BaseModel):
    """删除上传的请求体；`path` 必须落在本会话上传目录内。"""

    path: str = Field(min_length=1, max_length=4096)


@dataclass(frozen=True)
class UploadDeps:
    """会话上传路由依赖。

    `agent_client` 非空时经 A3 落盘；否则用本地 `ops_runtime` 的
    `store_upload`。`idempotency` 为 None 表示未启用控制面数据库，幂等不生效。
    """

    settings: Settings
    tenant: Callable[[AuthUser], WebTenant]
    rate_limit: Callable[[AuthUser], None]
    config_for: Callable[..., Any]
    set_config: Callable[[AuthUser, WebTenant, Any], None]
    reject_active: Callable[[AuthUser, str], None]
    reject_deleted: Callable[[AuthUser, str], None]
    agent_client: Any
    agent_upload: Callable[..., Awaitable[dict[str, Any]]]
    agent_json: Callable[..., Awaitable[dict[str, Any]]]
    ops_runtime: Callable[[WebTenant, Any], Any]
    workspace_uploaded_bytes: Callable[[AuthUser, str], int]
    idempotency: Any | None = None


def _upload_error(
    code: str, message: str, **details: Any
) -> HTTPException:
    """构造 413 上传错误，带稳定 `code` 与 `details` 便于前端提示。"""
    return HTTPException(
        status_code=413,
        detail={"code": code, "message": message, **details},
    )


def _idem_key(user: AuthUser, thread: str, raw: str) -> str:
    """把客户端幂等键散列成全局唯一键；空键返回空串表示不做幂等。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    # 幂等键是全局主键；按用户+会话命名空间，避免跨租户撞车。
    digest = hashlib.sha256(
        f"{user.name}:{thread}:{text}".encode()
    ).hexdigest()
    return f"session-upload:{digest[:40]}"


def _idem_begin(deps: UploadDeps, key: str) -> dict | None:
    """开始幂等事务；已有结果直接返回，进行中返回 409，非法键返回 400。"""
    if deps.idempotency is None or not key:
        return None
    try:
        return deps.idempotency.begin(
            key,
            "session.upload",
            ttl_s=int(deps.settings.idempotency_ttl_s or 600),
        )
    except IdempotencyInFlight as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "request.in_progress", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "request.invalid", "message": str(exc)},
        ) from exc


def _idem_finish(deps: UploadDeps, key: str, result: dict) -> None:
    """提交幂等结果，供同键重试命中。"""
    if deps.idempotency is not None and key:
        deps.idempotency.finish(
            key, result, ttl_s=int(deps.settings.idempotency_ttl_s or 600)
        )


def _idem_abort(deps: UploadDeps, key: str) -> None:
    """放弃幂等事务，允许同一键重试。"""
    if deps.idempotency is not None and key:
        deps.idempotency.abort(key)


def _upload_rows(
    workspace: str, internal: str
) -> tuple[list[dict[str, Any]], int]:
    """扫描会话上传目录，返回元数据与总字节；最多枚举 500 个文件。"""
    base = Path(workspace) / ".agent" / "uploads" / internal
    rows: list[dict[str, Any]] = []
    total = 0
    if not base.is_dir():
        return rows, total
    for path in sorted(base.rglob("*"))[:500]:
        if not path.is_file():
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        total += size
        rows.append(
            {
                "relative_path": path.relative_to(workspace).as_posix(),
                "bytes": size,
            }
        )
    return rows, total


def register_upload_routes(app: FastAPI, deps: UploadDeps) -> None:
    """注册会话上传的写入、列出与删除端点。"""

    @app.post("/api/sessions/{thread_id}/uploads")
    async def upload_files(
        thread_id: str,
        user: UserDep,
        files: Annotated[list[UploadFile], File()],
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key")
        ] = "",
    ) -> dict:
        """上传写入 `.agent/uploads`，不授予模型修改源码的能力。

        运行中（`reject_active`）拒绝上传，避免与正在跑的 agent 争用文件；
        先校验文件数/单文件/累计限额，再决定经 A3 还是本地落盘。
        """
        deps.rate_limit(user)
        public_thread = check_thread_id(thread_id)
        deps.reject_active(user, public_thread)
        settings = deps.settings
        limit_files = max(1, int(settings.web_max_upload_files))
        if len(files) > limit_files:
            raise _upload_error(
                "upload.too_many_files",
                f"单次最多上传 {limit_files} 个文件",
                limit=limit_files,
                received=len(files),
            )
        tenant = deps.tenant(user)
        config = deps.config_for(
            user, tenant, public_thread, create=False
        )
        if config is None:
            raise HTTPException(status_code=404, detail="会话不存在")

        async def _via_agent() -> dict:
            """经 A3 代理上传：在内存里读完并校验单文件/累计限额。"""
            payload: list[tuple[str, bytes, str]] = []
            total = 0
            for item in files:
                data = await item.read()
                if len(data) > settings.web_max_upload_bytes:
                    raise _upload_error(
                        "upload.file_too_large",
                        f"{item.filename} 超过单文件上传上限",
                        filename=item.filename or "upload.bin",
                        limit=settings.web_max_upload_bytes,
                        received=len(data),
                    )
                total += len(data)
                payload.append(
                    (
                        item.filename or "upload.bin",
                        data,
                        item.content_type or "application/octet-stream",
                    )
                )
            current = deps.workspace_uploaded_bytes(
                user, config.workspace
            )
            if current + total > settings.web_max_upload_total_bytes:
                raise _upload_error(
                    "upload.total_too_large",
                    "工作区累计上传超过上限",
                    limit=settings.web_max_upload_total_bytes,
                    current=current,
                    added=total,
                )
            result = await deps.agent_upload(
                user, tenant, config, public_thread, payload
            )
            added = sum(
                int(item.get("bytes", 0))
                for item in result.get("uploads", [])
            )
            config.uploaded_bytes += added
            deps.set_config(user, tenant, config)
            return result

        async def _locally() -> dict:
            """本地落盘：优先用 `UploadFile.size` 预检，逐文件再校验实际字节。"""
            runtime = deps.ops_runtime(tenant, config)
            internal = tenant.thread_id(public_thread)
            uploaded = []
            before_bytes = config.uploaded_bytes
            total_limit = settings.web_max_upload_total_bytes
            known_sizes: list[int] | None = []
            for item in files:
                size = getattr(item, "size", None)
                if size is None:
                    known_sizes = None
                    break
                if size > settings.web_max_upload_bytes:
                    raise _upload_error(
                        "upload.file_too_large",
                        f"{item.filename} 超过单文件上传上限",
                        filename=item.filename or "upload.bin",
                        limit=settings.web_max_upload_bytes,
                        received=int(size),
                    )
                known_sizes.append(int(size))
            if known_sizes is not None:
                current = deps.workspace_uploaded_bytes(
                    user, config.workspace
                )
                if current + sum(known_sizes) > total_limit:
                    raise _upload_error(
                        "upload.total_too_large",
                        "工作区累计上传超过上限",
                        limit=total_limit,
                        current=current,
                        added=sum(known_sizes),
                    )
            try:
                for item in files:
                    data = await item.read()
                    if len(data) > settings.web_max_upload_bytes:
                        raise _upload_error(
                            "upload.file_too_large",
                            f"{item.filename} 超过单文件上传上限",
                            filename=item.filename or "upload.bin",
                            limit=settings.web_max_upload_bytes,
                            received=len(data),
                        )
                    current = deps.workspace_uploaded_bytes(
                        user, config.workspace
                    )
                    if current + len(data) > total_limit:
                        raise _upload_error(
                            "upload.total_too_large",
                            "工作区累计上传超过上限",
                            limit=total_limit,
                            current=current,
                            added=len(data),
                        )
                    try:
                        saved = runtime.store_upload(
                            item.filename or "upload.bin",
                            data,
                            thread_id=internal,
                            max_bytes=settings.web_max_upload_bytes,
                        )
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=422, detail=str(exc)
                        ) from exc
                    except Exception as exc:  # noqa: BLE001 - 沙箱/路径错误要可读报出
                        raise HTTPException(
                            status_code=503,
                            detail=f"{type(exc).__name__}: {exc}",
                        ) from exc
                    config.uploaded_bytes += len(data)
                    uploaded.append(
                        {
                            **saved,
                            "name": item.filename or "upload.bin",
                            "content_type": item.content_type or "",
                        }
                    )
            finally:
                if config.uploaded_bytes != before_bytes:
                    deps.set_config(user, tenant, config)
                await runtime.aclose()
            return {"uploads": uploaded}

        key = _idem_key(user, public_thread, idempotency_key)
        cached = _idem_begin(deps, key)
        if cached is not None:
            return cached
        try:
            result = await (
                _via_agent()
                if deps.agent_client is not None
                else _locally()
            )
        except HTTPException:
            _idem_abort(deps, key)
            raise
        except Exception:
            _idem_abort(deps, key)
            raise
        _idem_finish(deps, key, result)
        return result

    @app.get("/api/sessions/{thread_id}/uploads")
    async def list_uploads(thread_id: str, user: UserDep) -> dict:
        """列出本会话已上传文件与配额用量（actual/accounted/workspace）。"""
        public_thread = check_thread_id(thread_id)
        deps.reject_deleted(user, public_thread)
        tenant = deps.tenant(user)
        config = deps.config_for(
            user, tenant, public_thread, create=False
        )
        if deps.agent_client is not None:
            data = await deps.agent_json(
                user, tenant, config, "GET",
                f"/v1/uploads/{public_thread}",
            )
            data["accounted_bytes"] = (
                config.uploaded_bytes if config else 0
            )
            data["workspace_bytes"] = deps.workspace_uploaded_bytes(
                user,
                config.workspace if config else tenant.workspace,
            )
            return data
        workspace = config.workspace if config else tenant.workspace
        internal = tenant.thread_id(public_thread)
        rows, actual = await asyncio.to_thread(
            _upload_rows, workspace, internal
        )
        settings = deps.settings
        return {
            "uploads": rows,
            "used_bytes": actual,
            "accounted_bytes": config.uploaded_bytes if config else 0,
            "max_file_bytes": settings.web_max_upload_bytes,
            "max_files_per_request": settings.web_max_upload_files,
            "max_total_bytes": settings.web_max_upload_total_bytes,
            "workspace_bytes": deps.workspace_uploaded_bytes(
                user, workspace
            ),
        }

    @app.delete("/api/sessions/{thread_id}/uploads")
    async def delete_upload(
        thread_id: str,
        request: UploadDeleteRequest,
        user: UserDep,
    ) -> dict:
        """删除本会话的一个上传文件；运行中拒绝，路径必须在本会话目录内。"""
        public_thread = check_thread_id(thread_id)
        deps.reject_active(user, public_thread)
        tenant = deps.tenant(user)
        config = deps.config_for(
            user, tenant, public_thread, create=False
        )
        if config is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        if deps.agent_client is not None:
            result = await deps.agent_json(
                user, tenant, config, "DELETE",
                f"/v1/uploads/{public_thread}",
                json_body={"path": request.path},
            )
            config.uploaded_bytes = max(
                0,
                config.uploaded_bytes - int(result.get("bytes", 0)),
            )
            deps.set_config(user, tenant, config)
            return result
        internal = tenant.thread_id(public_thread)
        prefix = f".agent/uploads/{internal}/"
        rel = request.path.strip().replace("\\", "/")
        # 先按前缀拒绝跨会话删除；再用 resolve + relative_to 防 .. 与符号链接。
        if not rel.startswith(prefix):
            raise HTTPException(status_code=422, detail="只能删除本会话的上传")
        root = Path(config.workspace).resolve()
        try:
            target = (root / rel).resolve()
            target.relative_to(root)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="路径越界") from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")
        size = target.stat().st_size
        target.unlink()
        config.uploaded_bytes = max(0, config.uploaded_bytes - size)
        deps.set_config(user, tenant, config)
        return {"ok": True, "bytes": size}
