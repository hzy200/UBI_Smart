"""A3/A4 侧的 A2L 接入端：接受客户端主动外连，持有 HostBrokerClient。

A2L 不监听；它连到 A3 的 loopback 端口后，本端用同一个 socket 发请求。
监听循环跑在独立线程里，工具层通过同步 `AcceptedHostCaller` 调用，
不把 asyncio 循环泄漏到主线程。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

from ubismart.host_broker.client import HostBrokerClient
from ubismart.host_broker.devices import DeviceRegistry
from ubismart.host_broker.errors import BrokerOpError
from ubismart.host_broker.protocol import GATEWAY_OFFLINE
from ubismart.host_broker.sync_client import GrantCache, call_with_grant
from ubismart.host_broker.transport import (
    ServerTlsConfig,
    TcpTransport,
    connect_tcp,
    start_tcp_server,
)

_LOG = logging.getLogger(__name__)


class AcceptedHostCaller:
    """同步工具层调用 A2L 的桥：把协程投递到 acceptor 事件循环并等结果。

    每个 A2L 连接复用一个实例，从而共享本地 grant 缓存（`GrantCache`），
    避免每次工具调用都重新走本地授权。连接断开时必须 `close()` 清缓存，
    重连后强制重新授权，防止旧授权跨连接被复用。
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        client: HostBrokerClient,
        *,
        client_id: str,
        request_timeout_s: float = 30.0,
    ) -> None:
        """保存事件循环、客户端、ID 与超时，并新建 grant 缓存。"""
        self.loop = loop
        self.client = client
        self.client_id = str(client_id)
        self.request_timeout_s = float(request_timeout_s)
        self._grants = GrantCache()

    def _run(self, coro, *, timeout: float | None = None):
        """把协程调度到 acceptor 循环并阻塞等待；默认在请求超时上留 5s 余量。"""
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return future.result(timeout=timeout or self.request_timeout_s + 5)

    def call(
        self,
        kind: str,
        *,
        workspace: dict[str, Any],
        payload: dict[str, Any],
        grant_id: str = "",
    ) -> dict[str, Any]:
        """执行一次 host typed op；离线时立即 `GATEWAY_OFFLINE`，不排队。"""
        if not self.client.is_online:
            raise BrokerOpError(GATEWAY_OFFLINE, "A2L 不在线")
        return call_with_grant(
            self._run,
            self.client,
            kind=kind,
            workspace=workspace,
            payload=payload,
            grant_id=grant_id,
            client_id=self.client_id,
            request_timeout_s=self.request_timeout_s,
            grants=self._grants,
        )

    def close(self) -> None:
        # 连接断开时清掉缓存，重连后必须重新走本地授权。
        """清空本地 grant 缓存，重连后需重新授权。"""
        self._grants.clear_all()


class HostBrokerAcceptor:
    """A3 侧接受 A2L 外连的监听端，持有多个连接的 client/caller。

    在独立线程跑事件循环，对工具层暴露同步 `caller_for()`。设备台账启用时
    后台周期重载并断开被吊销/失效的连接，`require_encrypted` 等要求由底层
    client 在校验 hello 时强制（fail closed）。
    """

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        client_id: str = "a3",
        security_tier: str = "lowpriv",
        heartbeat_s: float = 15.0,
        request_timeout_s: float = 30.0,
        tls: ServerTlsConfig | None = None,
        require_encrypted: bool = False,
        a2l_id: str = "",
        server_fingerprint: str = "",
        device_fingerprint: str = "",
        device_registry: DeviceRegistry | None = None,
        device_reload_s: float = 2.0,
    ) -> None:
        """保存监听/安全参数并初始化连接与任务状态。"""
        self.host = host
        self.port = int(port)
        self.client_id = client_id
        self.security_tier = security_tier
        self.heartbeat_s = float(heartbeat_s)
        self.request_timeout_s = float(request_timeout_s)
        self.tls = tls
        self.require_encrypted = bool(require_encrypted)
        self.a2l_id = str(a2l_id or "")
        self.server_fingerprint = str(server_fingerprint or "")
        self.device_fingerprint = str(device_fingerprint or "")
        self.device_registry = device_registry
        self.device_reload_s = max(0.5, float(device_reload_s))
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="a2l-acceptor",
            daemon=True,
        )
        self._ready = threading.Event()
        self._server: asyncio.Server | None = None
        self._clients: dict[str, HostBrokerClient] = {}
        # 每个 A2L 连接复用一个 caller，grant 缓存才能跨工具调用生效。
        self._callers: dict[str, AcceptedHostCaller] = {}
        self._client_ids: dict[str, tuple[str, str]] = {}
        self._watch_task: asyncio.Task[None] | None = None
        self._closed = False

    def start(self) -> int:
        """启动监听线程并等待就绪；返回实际监听端口（`port=0` 时系统分配）。"""
        self._thread.start()
        if not self._ready.wait(10):
            raise RuntimeError("A2L acceptor 启动超时")
        return self.port

    def _run_loop(self) -> None:
        """线程入口：初始化循环、启动服务后进入 run_forever。"""
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._start())
        self.loop.run_forever()

    async def _start(self) -> None:
        """在循环内真正开始监听；有台账时启动设备巡检任务并置就绪。"""
        self._server, self.port = await start_tcp_server(
            self._on_connection,
            host=self.host,
            port=self.port,
            tls=self.tls,
        )
        if self.device_registry is not None:
            self._watch_task = asyncio.create_task(self._watch_devices())
        self._ready.set()

    def _authorize_device(self, client: HostBrokerClient, hello) -> str:
        """返回空串表示通过；否则返回拒绝原因。"""
        if self.device_registry is None:
            return ""
        meta = dict(hello.meta or {})
        a2l_id = str(meta.get("a2l_id") or "")
        fingerprint = ""
        if client.transport is not None:
            fingerprint = client.transport.peer_cert_fingerprint()
        fingerprint = fingerprint or str(meta.get("device_fingerprint") or "")
        decision = self.device_registry.authorize(a2l_id, fingerprint)
        if not decision.allowed:
            return f"{a2l_id}: {decision.reason}"
        record = decision.record
        if record is not None and record.public_key:
            evidence = {
                "kind": str(meta.get("attestation_kind") or ""),
                "signature": str(
                    meta.get("attestation_signature") or ""
                ),
            }
            attested = self.device_registry.verify_attestation(
                record,
                a2l_id=a2l_id,
                nonce=client.hello_nonce,
                evidence=evidence,
            )
            if not attested.allowed:
                return f"{a2l_id}: {attested.reason}"
        return ""

    async def _watch_devices(self) -> None:
        """周期重载设备台账，对不再被授权的在线连接执行断开。"""
        assert self.device_registry is not None
        while not self._closed:
            await asyncio.sleep(self.device_reload_s)
            self.device_registry.reload_if_changed()
            for broker_id, client in list(self._clients.items()):
                a2l_id, fingerprint = self._client_ids.get(
                    broker_id, ("", "")
                )
                decision = self.device_registry.authorize(
                    a2l_id, fingerprint
                )
                if decision.allowed:
                    continue
                _LOG.warning(
                    "A2L 设备已失效，断开 %s：%s", broker_id, decision.reason
                )
                await self._drop_client(broker_id, client)

    async def _drop_client(
        self, broker_id: str, client: HostBrokerClient
    ) -> None:
        """移除并关闭一个连接及其 caller；caller.close 会清掉本地 grant 缓存。"""
        self._clients.pop(broker_id, None)
        self._client_ids.pop(broker_id, None)
        caller = self._callers.pop(broker_id, None)
        if caller is not None:
            caller.close()
        await client.close()

    async def _on_connection(self, transport: TcpTransport) -> None:
        """接入一台 A2L：握手 → 设备校验 → 登记，然后驻留直到断线。

        设备校验失败时直接返回（底层 transport 会在 finally 关闭），不让未
        授权的连接进入 `_clients`。同一 broker_id 重连会关闭旧连接，避免
        僵尸连接抢占。
        """
        client = HostBrokerClient(
            transport,
            client_id=self.client_id,
            security_tier=self.security_tier,
            heartbeat_s=self.heartbeat_s,
            request_timeout_s=self.request_timeout_s,
            # 有设备台账时允许多个 a2l_id，由台账逐台校验。
            a2l_id=(
                "" if self.device_registry is not None else self.a2l_id
            ),
            server_fingerprint=self.server_fingerprint,
            device_fingerprint=self.device_fingerprint,
            require_encrypted=self.require_encrypted,
        )
        try:
            hello = await client.connect()
            reason = self._authorize_device(client, hello)
            if reason:
                _LOG.warning("A2L 设备未通过校验：%s", reason)
                return
            broker_id = str(
                (hello.meta or {}).get("broker_id") or client.client_id
            )
            meta = dict(hello.meta or {})
            fingerprint = transport.peer_cert_fingerprint() or str(
                meta.get("device_fingerprint") or ""
            )
            _LOG.info("A2L connected: %s", broker_id)
            old = self._clients.get(broker_id)
            self._clients[broker_id] = client
            self._client_ids[broker_id] = (
                str(meta.get("a2l_id") or ""),
                fingerprint,
            )
            if old is not None:
                await old.close()
            while not self._closed and client.is_online:
                await asyncio.sleep(0.05)
        finally:
            for key, value in list(self._clients.items()):
                if value is client:
                    self._clients.pop(key, None)
                    self._client_ids.pop(key, None)
                    _LOG.warning("A2L 连接结束：%s", key)
            for key, caller in list(self._callers.items()):
                if caller.client is client:
                    self._callers.pop(key, None)
                    caller.close()
            await client.close()

    def clients(self) -> list[str]:
        """返回当前在线的 broker_id 列表（已排序）。"""
        return sorted(self._clients)

    def caller_for(self, broker_id: str) -> AcceptedHostCaller | None:
        """取得（或惰性创建）该连接的同步 caller；连接不存在返回 None。"""
        key = str(broker_id or "")
        client = self._clients.get(key)
        if client is None:
            self._callers.pop(key, None)
            return None
        caller = self._callers.get(key)
        if caller is None or caller.client is not client:
            caller = AcceptedHostCaller(
                self.loop,
                client,
                client_id=self.client_id,
                request_timeout_s=self.request_timeout_s,
            )
            self._callers[key] = caller
        return caller

    def stop(self) -> None:
        """优雅停机：取消巡检、关闭所有连接、停服务并结束循环线程。"""
        self._closed = True

        async def _stop() -> None:
            """异步收尾：取消巡检、关闭所有连接并清空缓存。"""
            if self._watch_task is not None:
                self._watch_task.cancel()
                try:
                    await self._watch_task
                except (asyncio.CancelledError, Exception):
                    pass
            for client in list(self._clients.values()):
                await client.close()
            self._clients.clear()
            self._client_ids.clear()
            self._callers.clear()
            # 给 _on_connection 一个检查 closed / offline 的机会，避免在
            # transport 处理任务仍 pending 时停掉事件循环。
            await asyncio.sleep(0.1)
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()

        try:
            asyncio.run_coroutine_threadsafe(_stop(), self.loop).result(5)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(5)
            self.loop.close()


async def connect_a2l_outbound(url: str) -> TcpTransport:
    """给 A2L 进程用：主动连到 A3 的监听端。"""
    return await connect_tcp(url)
