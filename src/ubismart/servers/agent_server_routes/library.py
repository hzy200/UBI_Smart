"""A3 资料库路由：异步上传/重建任务、状态、取消与检索。

资料库按用户跨工作区保存，正文与索引在 A4；A2 只持元数据，不解析正文。
解析/切块可能在 catalog 锁外耗时，因此上传与重建都落成**后台任务**，
用信号量限制并发，任务状态可查询、可协作式取消。模型侧只能经
`library_search` 主动检索，本路由给 A2/前端做管理与自测。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from ubismart.agent_protocol import AgentContext
from ubismart.library.models import (
    LibraryError,
    LibraryNotFound,
    LibraryQuotaExceeded,
    LibraryTooLarge,
    SupportedFormatError,
)

_LOG = logging.getLogger(__name__)
_TASKS: set[asyncio.Task] = set()


@dataclass(frozen=True)
class LibraryDeps:
    """路由依赖注入：上下文解析、runtime 生命周期与后台任务并发上限。"""

    context: Callable[[Request], AgentContext]
    new_runtime: Callable[[AgentContext], Any]
    close_runtime: Callable[[Any], Awaitable[None]]
    max_concurrent_jobs: int = 2


class LibraryTagsBody(BaseModel):
    """`PATCH /v1/library/items/{id}` 请求体：资料条目标签（最多 20 个）。"""

    tags: list[str] = Field(default_factory=list, max_length=20)


def _http_error(exc: Exception) -> HTTPException:
    """把资料库领域异常映射为稳定 HTTP 状态码（404/413/422/500）。"""
    if isinstance(exc, LibraryNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (LibraryTooLarge, LibraryQuotaExceeded)):
        return HTTPException(status_code=413, detail=str(exc))
    if isinstance(exc, (SupportedFormatError, LibraryError)):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(
        status_code=500,
        detail=f"{type(exc).__name__}: {exc}",
    )


def register_library_routes(app: FastAPI, deps: LibraryDeps) -> None:
    """注册资料库管理/检索路由，并初始化后台任务并发信号量。"""
    semaphore = asyncio.Semaphore(max(1, int(deps.max_concurrent_jobs)))

    async def _run_job(runtime: Any, job_id: str) -> None:
        """在信号量内同步执行一个资料库任务；失败标记 failed 并关闭 runtime。"""
        async with semaphore:
            try:
                await asyncio.to_thread(runtime.library_process_job, job_id)
            except Exception as exc:  # noqa: BLE001 - 单个任务失败不能拖垮事件循环
                _LOG.exception("library job %s failed", job_id)
                try:
                    await asyncio.to_thread(
                        runtime.library_fail_job,
                        job_id,
                        f"{type(exc).__name__}: {exc}",
                    )
                except Exception:  # noqa: BLE001
                    _LOG.exception("library job %s could not be failed", job_id)
            finally:
                await deps.close_runtime(runtime)

    def _schedule(runtime: Any, job_id: str) -> None:
        """启动后台任务并用模块级集合持有强引用，防止被 GC 提前回收。"""
        task = asyncio.create_task(_run_job(runtime, job_id))
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)

    @app.post("/v1/library/items", status_code=202)
    async def upload(
        request: Request,
        file: Annotated[UploadFile, File()],
    ) -> dict:
        """上传资料文件并异步索引；立即返回 202、条目与任务信息。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            started = await asyncio.to_thread(
                runtime.library_start_ingest,
                file.filename or "upload.bin",
                await file.read(),
                content_type=file.content_type or "",
            )
        except Exception as exc:  # noqa: BLE001 - 统一映射成 HTTP 错误
            await deps.close_runtime(runtime)
            raise _http_error(exc) from exc
        job = started.get("job")
        if isinstance(job, dict):
            _schedule(runtime, str(job["job_id"]))
        else:
            await deps.close_runtime(runtime)
        return {
            "items": [started.get("item")],
            "jobs": [job] if isinstance(job, dict) else [],
        }

    @app.get("/v1/library/search")
    async def search(
        request: Request,
        q: str,
        top_k: int = 8,
        mode: str = "",
        tags: str = "",
    ) -> dict:
        """按词法/向量/hybrid 检索资料库，返回前 `top_k` 条命中。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            hits = await asyncio.to_thread(
                runtime.library_search,
                q,
                top_k=top_k,
                mode=mode,
                tags=[item for item in tags.split(",") if item],
            )
            return {"query": q, "hits": hits}
        except Exception as exc:  # noqa: BLE001
            raise _http_error(exc) from exc
        finally:
            await deps.close_runtime(runtime)

    @app.get("/v1/library/items")
    async def list_items(
        request: Request,
        limit: int = 50,
        offset: int = 0,
        status: str = "",
        tag: str = "",
        q: str = "",
    ) -> dict:
        """分页列出资料条目，可按状态/标签/名称过滤。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return await asyncio.to_thread(
                runtime.library_list,
                limit=limit,
                offset=offset,
                status=status,
                tag=tag,
                q=q,
            )
        except Exception as exc:  # noqa: BLE001
            raise _http_error(exc) from exc
        finally:
            await deps.close_runtime(runtime)

    @app.get("/v1/library/items/{item_id}")
    async def get_item(item_id: str, request: Request) -> dict:
        """读取单个资料条目的元数据。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return await asyncio.to_thread(runtime.library_get, item_id)
        except Exception as exc:  # noqa: BLE001
            raise _http_error(exc) from exc
        finally:
            await deps.close_runtime(runtime)

    @app.get("/v1/library/items/{item_id}/detail")
    async def get_detail(
        item_id: str, request: Request, chunk_limit: int = 20
    ) -> dict:
        """读取条目详情（outline + 前 `chunk_limit` 个 chunk 片段）。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return await asyncio.to_thread(
                runtime.library_detail, item_id, chunk_limit=chunk_limit
            )
        except Exception as exc:  # noqa: BLE001
            raise _http_error(exc) from exc
        finally:
            await deps.close_runtime(runtime)

    @app.patch("/v1/library/items/{item_id}")
    async def set_tags(
        item_id: str, body: LibraryTagsBody, request: Request
    ) -> dict:
        """整体覆盖条目标签。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return await asyncio.to_thread(
                runtime.library_set_tags, item_id, body.tags
            )
        except Exception as exc:  # noqa: BLE001
            raise _http_error(exc) from exc
        finally:
            await deps.close_runtime(runtime)

    @app.delete("/v1/library/items/{item_id}")
    async def delete_item(
        item_id: str, request: Request, purge: bool = False
    ) -> dict:
        """删除条目；默认软删，`purge=true` 才物理清除。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return await asyncio.to_thread(
                runtime.library_delete, item_id, purge=purge
            )
        except Exception as exc:  # noqa: BLE001
            raise _http_error(exc) from exc
        finally:
            await deps.close_runtime(runtime)

    @app.post("/v1/library/items/{item_id}/reindex", status_code=202)
    async def reindex_item(item_id: str, request: Request) -> dict:
        """重建单个条目的索引（异步任务，202）。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            started = await asyncio.to_thread(
                runtime.library_start_reindex, item_id
            )
        except Exception as exc:  # noqa: BLE001
            await deps.close_runtime(runtime)
            raise _http_error(exc) from exc
        job = started.get("job")
        if isinstance(job, dict):
            _schedule(runtime, str(job["job_id"]))
        else:
            await deps.close_runtime(runtime)
        return started

    @app.post("/v1/library/reindex-all", status_code=202)
    async def reindex_all(request: Request) -> dict:
        """重建该用户全部条目索引（异步任务，202）。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            started = await asyncio.to_thread(
                runtime.library_start_reindex_all
            )
        except Exception as exc:  # noqa: BLE001
            await deps.close_runtime(runtime)
            raise _http_error(exc) from exc
        job = started.get("job")
        if isinstance(job, dict):
            _schedule(runtime, str(job["job_id"]))
        else:
            await deps.close_runtime(runtime)
        return started

    @app.get("/v1/library/jobs")
    async def list_jobs(request: Request) -> dict:
        """列出资料库索引任务（含阶段/进度/错误）。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return await asyncio.to_thread(runtime.library_list_jobs)
        except Exception as exc:  # noqa: BLE001
            raise _http_error(exc) from exc
        finally:
            await deps.close_runtime(runtime)

    @app.get("/v1/library/jobs/{job_id}")
    async def get_job(job_id: str, request: Request) -> dict:
        """读取单个索引任务的状态。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return await asyncio.to_thread(runtime.library_get_job, job_id)
        except Exception as exc:  # noqa: BLE001
            raise _http_error(exc) from exc
        finally:
            await deps.close_runtime(runtime)

    @app.post("/v1/library/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, request: Request) -> dict:
        """请求取消索引任务（协作式，返回当前状态）。"""
        context = deps.context(request)
        runtime = deps.new_runtime(context)
        try:
            return await asyncio.to_thread(
                runtime.library_cancel_job, job_id
            )
        except Exception as exc:  # noqa: BLE001
            raise _http_error(exc) from exc
        finally:
            await deps.close_runtime(runtime)
