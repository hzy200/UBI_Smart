"""A2 → A3 的内部客户端（Phase B4）。

A2 不执行图、不持有 runtime；它把运行生命周期请求转发给独立 Agent Server。
上下文（租户/工作区/权限/模型）放在签名受控的内部请求头里，Agent Server
只信任持有内部 token 的 A2。

SSE 保持原始字节透传，避免 A2 重新序列化事件、破坏 `id:`/`data:` 帧与
`Last-Event-ID` 语义。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote

import httpx

from ubismart.agent_protocol import (
    AgentContext,
    AgentMeta,
    AgentRunRequest,
    sign_context,
)
from ubismart.platform.request_context import REQUEST_ID_HEADER, current_request_id


class AgentClientError(RuntimeError):
    """Agent Server 返回 HTTP ≥400 时抛出，携带状态码与响应正文。"""

    def __init__(self, status_code: int, detail: str) -> None:
        """保存状态码与错误详情，供上层转成对应的控制面响应。"""
        super().__init__(detail or f"Agent Server HTTP {status_code}")
        self.status_code = status_code
        self.detail = detail


@dataclass
class AgentStream:
    """一个已打开的 Agent SSE 响应；用完必须 close。"""

    response: httpx.Response
    client: httpx.AsyncClient

    @property
    def status_code(self) -> int:
        """已打开响应的 HTTP 状态码。"""
        return int(self.response.status_code)

    @property
    def headers(self) -> dict[str, str]:
        """响应头快照（用于透传 SSE 的 `Content-Type` 等）。"""
        return dict(self.response.headers)

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        """按原始字节逐块产出 SSE 数据，结束时自动关闭连接。

        刻意不解码/不重新序列化，保留 `id:`/`data:` 帧与原始字节边界。
        """
        try:
            async for chunk in self.response.aiter_raw():
                yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        """关闭响应及其底层客户端；重复调用安全。"""
        try:
            await self.response.aclose()
        finally:
            await self.client.aclose()


class AgentClient(Protocol):
    """A2 → A3 内部客户端的接口契约。

    所有方法都要求 `AgentContext`（租户/工作区/权限/模型），由实现签名后放入
    内部请求头；A3 只信任持内部 token 的 A2。返回 `AgentStream` 的方法用于
    SSE，其余返回 JSON 字典。
    """

    async def probe(self) -> AgentMeta:
        """读取 Agent 元信息，供启动时版本/能力握手。"""
        ...

    async def open_run(self, request: AgentRunRequest) -> AgentStream:
        """发起一次新运行，返回 SSE 流。"""
        ...

    async def open_stream(
        self, context: AgentContext, thread_id: str, *, after: int = 0
    ) -> AgentStream:
        """订阅或重放某 thread 的事件流；`after` 为起始 `seq`。"""
        ...

    async def open_resume(
        self,
        context: AgentContext,
        thread_id: str,
        decisions: dict[str, bool],
    ) -> AgentStream:
        """带着审批决定（call_id → 是否批准）恢复挂起的运行。"""
        ...

    async def open_resume_steering(
        self, context: AgentContext, thread_id: str
    ) -> AgentStream:
        """恢复因 steering（如 pause）挂起的运行。"""
        ...

    async def steer(
        self,
        context: AgentContext,
        thread_id: str,
        *,
        action: str,
        text: str = "",
        role: str = "explore",
    ) -> dict:
        """投递运行中干预指令（pause/cancel/add/replan 等），返回确认结果。"""
        ...

    async def approvals(
        self, context: AgentContext, thread_id: str
    ) -> dict:
        """查询该 thread 当前待审批的调用。"""
        ...

    async def status(
        self, context: AgentContext, thread_id: str
    ) -> dict:
        """查询该 thread 的运行状态。"""
        ...

    async def history(
        self,
        context: AgentContext,
        thread_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict:
        """分页读取该 thread 的历史事件/消息。"""
        ...

    async def json_request(
        self,
        context: AgentContext,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
    ) -> dict:
        """对 Agent Server 任意路径发起 JSON 请求（内部转发用）。"""
        ...

    async def raw_request(
        self,
        context: AgentContext,
        path: str,
        *,
        params: dict | None = None,
        range_header: str = "",
        if_none_match: str = "",
    ) -> tuple[int, dict[str, str], bytes]:
        """GET 原始字节响应，返回 `(状态码, 头, 正文)`，供文件/artifact 透传。"""
        ...

    async def register_host_workspace(
        self, context: AgentContext
    ) -> dict:
        """向 A3 注册 host 工作区（A2L 场景）。"""
        ...

    async def upload_files(
        self,
        context: AgentContext,
        thread_id: str,
        files: list[tuple[str, bytes, str]],
    ) -> dict:
        """把会话附件上传到指定 thread（`(文件名, 字节, content-type)` 列表）。"""
        ...

    async def upload_library_file(
        self,
        context: AgentContext,
        name: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> dict:
        """向每用户资料库上传单个文件。"""
        ...

    async def workspace_import_start(
        self,
        context: AgentContext,
        *,
        source_path: str,
        mode: str = "copy",
        quota_bytes: int = 0,
        max_files: int = 200_000,
        max_bytes: int = 0,
    ) -> dict:
        """启动工作区导入异步 job，返回 job 信息。"""
        ...

    async def workspace_import_status(
        self, context: AgentContext, job_id: str
    ) -> dict:
        """查询工作区导入 job 状态。"""
        ...

    async def workspace_import_cancel(
        self, context: AgentContext, job_id: str
    ) -> dict:
        """取消工作区导入 job。"""
        ...

    async def workspace_upload_start(
        self,
        context: AgentContext,
        *,
        file_path: str,
        filename: str,
        content_type: str = "application/octet-stream",
        quota_bytes: int = 0,
        max_files: int = 200_000,
        max_bytes: int = 0,
    ) -> dict:
        """启动工作区归档上传 job；`file_path` 为 A2 本机待发文件。"""
        ...

    async def workspace_upload_status(
        self, context: AgentContext, job_id: str
    ) -> dict:
        """查询工作区上传 job 状态。"""
        ...

    async def workspace_upload_cancel(
        self, context: AgentContext, job_id: str
    ) -> dict:
        """取消工作区上传 job。"""
        ...

    async def workspace_rollback(
        self,
        context: AgentContext,
        *,
        revision_id: str,
        git_commit: str,
    ) -> dict:
        """把工作区回滚到指定 revision/git 提交。"""
        ...

    async def workspace_restore(
        self,
        context: AgentContext,
        *,
        revision_id: str,
        archive_path: str,
        archive_sha256: str = "",
        git_commit: str = "",
    ) -> dict:
        """从归档恢复工作区；可带 sha256 校验与目标提交。"""
        ...

    async def workspace_archive_delete(
        self, context: AgentContext, archive_path: str
    ) -> dict:
        """删除某份工作区归档。"""
        ...

    async def aclose(self) -> None:
        """释放客户端持有的连接等资源。"""
        ...


class HttpAgentClient:
    """基于 httpx 的 `AgentClient` 实现。

    每个请求都带内部 Bearer token；可选 `hmac_key` 对 `X-Agent-Context`
    签名，防止上下文被中间环节篡改。内部调用一律 `trust_env=False`，避免
    被系统代理劫持。
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        hmac_key: str = "",
    ) -> None:
        """保存连接参数；`base_url`/`token` 为空时抛 `ValueError`（配置失败即早退）。"""
        self.base_url = str(base_url or "").rstrip("/")
        self.token = str(token or "")
        if not self.base_url:
            raise ValueError("Agent Server URL 为空")
        if not self.token:
            raise ValueError("Agent Server 内部 token 为空")
        self.timeout = timeout
        self.transport = transport
        self.hmac_key = str(hmac_key or "")

    def _headers(self, context: AgentContext) -> dict[str, str]:
        """组装内部请求头：Bearer token、编码后的上下文、可选 HMAC 与 request id。"""
        header = context.to_header()
        headers = {
            "Authorization": f"Bearer {self.token}",
            "X-Agent-Context": header,
        }
        signature = sign_context(header, self.hmac_key)
        if signature:
            headers["X-Agent-Signature"] = signature
        request_id = current_request_id()
        if request_id:
            headers[REQUEST_ID_HEADER] = request_id
        return headers

    def _client(self) -> httpx.AsyncClient:
        """构造单次请求用的客户端；读超时设为 `None` 以支持长连 SSE。"""
        return httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(
                connect=min(self.timeout, 10.0),
                read=None,
                write=self.timeout,
                pool=self.timeout,
            ),
            transport=self.transport,
            # 内部 loopback 调用不能走系统 HTTP(S)_PROXY；Windows 桌面上
            # 用户级代理会让 127.0.0.1 请求被转发到外部代理。
            trust_env=False,
        )

    async def _open(
        self,
        method: str,
        path: str,
        context: AgentContext,
        **kwargs,
    ) -> AgentStream:
        """发起流式请求并返回包装后的 `AgentStream`。

        HTTP ≥400 时读取正文、关闭连接并抛 `AgentClientError`，不把错误响应
        当流返回。成功则把响应的生命周期交给调用方关闭。
        """
        client = self._client()
        request = client.build_request(
            method, path, headers=self._headers(context), **kwargs
        )
        try:
            response = await client.send(request, stream=True)
        except Exception:
            await client.aclose()
            raise
        if response.status_code >= 400:
            body = (await response.aread()).decode("utf-8", "replace")
            await response.aclose()
            await client.aclose()
            raise AgentClientError(response.status_code, body)
        return AgentStream(response=response, client=client)

    async def _json(
        self,
        method: str,
        path: str,
        context: AgentContext,
        **kwargs,
    ) -> dict:
        """发起普通 JSON 请求并返回解析后的 dict；HTTP ≥400 抛 `AgentClientError`。"""
        async with self._client() as client:
            response = await client.request(
                method, path, headers=self._headers(context), **kwargs
            )
            if response.status_code >= 400:
                raise AgentClientError(
                    response.status_code, response.text
                )
            return response.json()

    async def probe(self) -> AgentMeta:
        """读取 Agent 元信息；握手用短超时，避免 A3 卡住时拖死 A2 启动。"""
        timeout = min(max(1.0, float(self.timeout)), 10.0)
        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            transport=self.transport,
            trust_env=False,
        ) as client:
            response = await client.get(
                "/v1/meta",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            if response.status_code >= 400:
                raise AgentClientError(
                    response.status_code, response.text
                )
            return AgentMeta.from_dict(response.json())

    async def open_run(self, request: AgentRunRequest) -> AgentStream:
        """POST `/v1/runs` 发起新运行并返回事件流。"""
        return await self._open(
            "POST",
            "/v1/runs",
            request.context,
            json={
                "prompt": request.prompt,
                "thread_id": request.thread_id,
            },
        )

    async def open_stream(
        self, context: AgentContext, thread_id: str, *, after: int = 0
    ) -> AgentStream:
        """订阅 thread 事件流；`thread_id` 经 URL 编码，`after` 夹为非负整数。"""
        return await self._open(
            "GET",
            f"/v1/stream/{quote(thread_id, safe='')}",
            context,
            params={"after": max(0, int(after))},
        )

    async def open_resume(
        self,
        context: AgentContext,
        thread_id: str,
        decisions: dict[str, bool],
    ) -> AgentStream:
        """POST `/v1/resume/{thread}`，携带 `call_id → 是否批准` 的审批决定。"""
        return await self._open(
            "POST",
            f"/v1/resume/{quote(thread_id, safe='')}",
            context,
            json={"decisions": decisions},
        )

    async def open_resume_steering(
        self, context: AgentContext, thread_id: str
    ) -> AgentStream:
        """POST `/v1/resume_steering/{thread}`，恢复因 steering 挂起的运行。"""
        return await self._open(
            "POST",
            f"/v1/resume_steering/{quote(thread_id, safe='')}",
            context,
        )

    async def steer(
        self,
        context: AgentContext,
        thread_id: str,
        *,
        action: str,
        text: str = "",
        role: str = "explore",
    ) -> dict:
        """POST `/v1/steer/{thread}` 投递一条干预指令（action/text/role）。"""
        return await self._json(
            "POST",
            f"/v1/steer/{quote(thread_id, safe='')}",
            context,
            json={"action": action, "text": text, "role": role},
        )

    async def approvals(
        self, context: AgentContext, thread_id: str
    ) -> dict:
        """GET `/v1/approvals/{thread}` 查询待审批调用。"""
        return await self._json(
            "GET",
            f"/v1/approvals/{quote(thread_id, safe='')}",
            context,
        )

    async def status(
        self, context: AgentContext, thread_id: str
    ) -> dict:
        """GET `/v1/status/{thread}` 查询运行状态。"""
        return await self._json(
            "GET",
            f"/v1/status/{quote(thread_id, safe='')}",
            context,
        )

    async def history(
        self,
        context: AgentContext,
        thread_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict:
        """GET `/v1/history/{thread}` 分页读取历史；`limit`/`offset` 做下限夹取。"""
        params: dict[str, int] = {"offset": max(0, int(offset))}
        if limit is not None:
            params["limit"] = max(1, int(limit))
        return await self._json(
            "GET",
            f"/v1/history/{quote(thread_id, safe='')}",
            context,
            params=params,
        )

    async def json_request(
        self,
        context: AgentContext,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
    ) -> dict:
        """对任意 `method`/`path` 发起 JSON 请求并把 `method` 规范为大写。"""
        return await self._json(
            method.upper(), path, context, params=params, json=json
        )

    async def raw_request(
        self,
        context: AgentContext,
        path: str,
        *,
        params: dict | None = None,
        range_header: str = "",
        if_none_match: str = "",
    ) -> tuple[int, dict[str, str], bytes]:
        """GET 原始字节并把 `Range`/`If-None-Match` 透传给 A3（用于文件/缓存）。"""
        headers = self._headers(context)
        if range_header:
            headers["Range"] = range_header
        if if_none_match:
            headers["If-None-Match"] = if_none_match
        async with self._client() as client:
            response = await client.get(path, headers=headers, params=params)
            if response.status_code >= 400:
                raise AgentClientError(response.status_code, response.text)
            return (
                int(response.status_code),
                dict(response.headers),
                response.content,
            )

    async def register_host_workspace(
        self, context: AgentContext
    ) -> dict:
        """POST `/v1/host-workspaces/register` 注册 host 工作区。"""
        return await self._json(
            "POST", "/v1/host-workspaces/register", context
        )

    async def upload_files(
        self,
        context: AgentContext,
        thread_id: str,
        files: list[tuple[str, bytes, str]],
    ) -> dict:
        """以 multipart 上传会话附件到 `/v1/uploads/{thread}`。"""
        multipart = [
            ("files", (name, data, content_type))
            for name, data, content_type in files
        ]
        return await self._json(
            "POST",
            f"/v1/uploads/{quote(thread_id, safe='')}",
            context,
            files=multipart,
        )

    async def upload_library_file(
        self,
        context: AgentContext,
        name: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> dict:
        """以 multipart 向资料库 `/v1/library/items` 上传单个文件。"""
        return await self._json(
            "POST",
            "/v1/library/items",
            context,
            files={"file": (name, data, content_type)},
        )

    async def workspace_import_start(
        self,
        context: AgentContext,
        *,
        source_path: str,
        mode: str = "copy",
        quota_bytes: int = 0,
        max_files: int = 200_000,
        max_bytes: int = 0,
    ) -> dict:
        """POST `/v1/workspaces/import` 启动导入；`quota/max_*` 下限夹取。"""
        return await self._json(
            "POST",
            "/v1/workspaces/import",
            context,
            json={
                "source_path": str(source_path),
                "mode": str(mode or "copy"),
                "quota_bytes": max(0, int(quota_bytes)),
                "max_files": max(1, int(max_files)),
                "max_bytes": max(0, int(max_bytes)),
            },
        )

    async def workspace_import_status(
        self, context: AgentContext, job_id: str
    ) -> dict:
        """GET 查询导入 job 状态。"""
        return await self._json(
            "GET",
            f"/v1/workspaces/import/{quote(str(job_id), safe='')}",
            context,
        )

    async def workspace_import_cancel(
        self, context: AgentContext, job_id: str
    ) -> dict:
        """DELETE 取消导入 job。"""
        return await self._json(
            "DELETE",
            f"/v1/workspaces/import/{quote(str(job_id), safe='')}",
            context,
        )

    async def workspace_upload_start(
        self,
        context: AgentContext,
        *,
        file_path: str,
        filename: str,
        content_type: str = "application/octet-stream",
        quota_bytes: int = 0,
        max_files: int = 200_000,
        max_bytes: int = 0,
    ) -> dict:
        """POST `/v1/workspaces/uploads` 启动归档上传 job。"""
        # 从磁盘流式发送，避免 A2 把整包读进内存。
        with open(file_path, "rb") as handle:
            return await self._json(
                "POST",
                "/v1/workspaces/uploads",
                context,
                data={
                    "quota_bytes": str(max(0, int(quota_bytes))),
                    "max_files": str(max(1, int(max_files))),
                    "max_bytes": str(max(0, int(max_bytes))),
                },
                files=[
                    (
                        "archive",
                        (
                            str(filename or "upload.bin"),
                            handle,
                            str(
                                content_type
                                or "application/octet-stream"
                            ),
                        ),
                    )
                ],
            )

    async def workspace_upload_status(
        self, context: AgentContext, job_id: str
    ) -> dict:
        """GET 查询上传 job 状态。"""
        return await self._json(
            "GET",
            f"/v1/workspaces/uploads/{quote(str(job_id), safe='')}",
            context,
        )

    async def workspace_upload_cancel(
        self, context: AgentContext, job_id: str
    ) -> dict:
        """DELETE 取消上传 job。"""
        return await self._json(
            "DELETE",
            f"/v1/workspaces/uploads/{quote(str(job_id), safe='')}",
            context,
        )

    async def workspace_rollback(
        self,
        context: AgentContext,
        *,
        revision_id: str,
        git_commit: str,
    ) -> dict:
        """POST `/v1/workspaces/rollback` 将工作区回滚到指定 revision。"""
        return await self._json(
            "POST",
            "/v1/workspaces/rollback",
            context,
            json={
                "revision_id": str(revision_id),
                "git_commit": str(git_commit),
            },
        )

    async def workspace_restore(
        self,
        context: AgentContext,
        *,
        revision_id: str,
        archive_path: str,
        archive_sha256: str = "",
        git_commit: str = "",
    ) -> dict:
        """POST `/v1/workspaces/restore` 从归档恢复工作区（可带 sha256 校验）。"""
        return await self._json(
            "POST",
            "/v1/workspaces/restore",
            context,
            json={
                "revision_id": str(revision_id),
                "archive_path": str(archive_path),
                "archive_sha256": str(archive_sha256),
                "git_commit": str(git_commit),
            },
        )

    async def workspace_archive_delete(
        self, context: AgentContext, archive_path: str
    ) -> dict:
        """DELETE `/v1/workspaces/revisions/archive` 删除某份归档。"""
        return await self._json(
            "DELETE",
            "/v1/workspaces/revisions/archive",
            context,
            json={"archive_path": str(archive_path)},
        )

    async def aclose(self) -> None:
        """无持久连接可关，保持接口一致性；恒返回 `None`。"""
        return None
