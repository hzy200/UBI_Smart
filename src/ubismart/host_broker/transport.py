"""A2L 传输抽象。

生产传输是 A2L 主动外连的 TLS；本地测试用内存传输验证协议与生命周期。
mTLS 由调用方显式提供证书配置；未配置时保持旧的 loopback/TCP 行为。
"""

from __future__ import annotations

import asyncio
import hashlib
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from ubismart.host_broker.protocol import MAX_FRAME_BYTES


class Transport(Protocol):
    """传输抽象：换行分隔帧 + 加密/身份元数据，不关心帧语义。

    `is_encrypted`/`peer_cert_fingerprint` 供握手阶段做通道与身份绑定；
    内存实现可模拟对端证书，生产 TLS 从真实连接读取。
    """

    async def send(self, data: str) -> None:
        """发送一帧文本；连接不可用时抛错。"""
        ...

    async def recv(self) -> str | None:
        """接收一帧文本；对端关闭返回 None。"""
        ...

    async def close(self) -> None:
        """关闭传输并释放底层连接。"""
        ...

    def is_encrypted(self) -> bool:
        """通道是否为加密传输。"""
        ...

    def peer_cert_fingerprint(self) -> str:
        """对端证书 DER 的 sha256（hex），无证书返回空串。"""
        ...


@dataclass(frozen=True, slots=True)
class TlsConfig:
    """A2L 作为 TLS 客户端时的配置。"""

    ca: str = ""
    cert: str = ""
    key: str = ""
    server_name: str = ""
    require_client_cert: bool = True
    check_hostname: bool = True


@dataclass(frozen=True, slots=True)
class ServerTlsConfig:
    """A3/A2 作为 TLS 服务端时的配置。"""

    cert: str
    key: str
    ca: str = ""
    require_client_cert: bool = True


def certificate_fingerprint(path: str) -> str:
    """返回 PEM 证书 DER 的 SHA-256（hex）；用于 a2l_id/设备绑定。"""
    pem = Path(path).read_text(encoding="ascii")
    der = ssl.PEM_cert_to_DER_cert(pem)
    return hashlib.sha256(der).hexdigest()


def _client_context(tls: TlsConfig) -> ssl.SSLContext:
    """构造 A2L 客户端 TLS 上下文；开启主机名校验，证书/私钥必须成对。"""

    context = ssl.create_default_context(
        ssl.Purpose.SERVER_AUTH, cafile=tls.ca or None
    )
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = bool(tls.check_hostname)
    if tls.require_client_cert:
        if not tls.cert or not tls.key:
            raise ValueError("mTLS 需要客户端证书与私钥")
    if tls.cert or tls.key:
        if not tls.cert or not tls.key:
            raise ValueError("客户端证书与私钥必须同时提供")
        context.load_cert_chain(tls.cert, tls.key)
    return context


def _server_context(tls: ServerTlsConfig) -> ssl.SSLContext:
    """构造服务端 TLS 上下文；要求客户端证书时必须有 CA 且强制校验。"""

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tls.cert, tls.key)
    if tls.require_client_cert:
        if not tls.ca:
            raise ValueError("要求客户端证书时必须提供 CA")
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(tls.ca)
    else:
        context.verify_mode = ssl.CERT_NONE
    return context


class MemoryTransport:
    """单向管道：写入 `outbox`，从 `inbox` 读取；`None` 表示对端关闭。"""

    def __init__(
        self,
        inbox: asyncio.Queue[str | None],
        outbox: asyncio.Queue[str | None],
        *,
        peer_identity: dict[str, str] | None = None,
    ) -> None:
        """绑定双向内存队列与可选的对端身份。"""
        self._inbox = inbox
        self._outbox = outbox
        self._closed = False
        self._peer_identity = dict(peer_identity or {})

    async def send(self, data: str) -> None:
        """写入对端 inbox；已关闭则抛 `ConnectionError`。"""

        if self._closed:
            raise ConnectionError("transport closed")
        await self._outbox.put(data)

    async def recv(self) -> str | None:
        """读取本端 inbox；`None` 表示对端关闭。"""

        return await self._inbox.get()

    async def close(self) -> None:
        """标记关闭并向两个方向投递 `None`，唤醒双方 recv 循环。"""

        if not self._closed:
            self._closed = True
            # 唤醒本地 recv 与对端 recv；单边 close 也必须能停止本端循环。
            await self._inbox.put(None)
            await self._outbox.put(None)

    def is_encrypted(self) -> bool:
        """测试注入的对端加密标记。"""

        return bool(self._peer_identity.get("encrypted"))

    def peer_cert_fingerprint(self) -> str:
        """测试注入的对端证书指纹（hex）。"""

        return str(self._peer_identity.get("fingerprint") or "")


def memory_transport_pair(
    *,
    client_peer: dict[str, str] | None = None,
    server_peer: dict[str, str] | None = None,
) -> tuple[MemoryTransport, MemoryTransport]:
    """返回 (client, server) 两个端点。

    `client_peer` 描述 client 看到的对端（A2L），`server_peer` 描述
    server 看到的对端（A3），用于协议级身份绑定测试。
    """
    to_server: asyncio.Queue[str | None] = asyncio.Queue()
    to_client: asyncio.Queue[str | None] = asyncio.Queue()
    client = MemoryTransport(
        inbox=to_client, outbox=to_server, peer_identity=client_peer
    )
    server = MemoryTransport(
        inbox=to_server, outbox=to_client, peer_identity=server_peer
    )
    return client, server


class TcpTransport:
    """loopback/内网 TCP 上的换行分隔 JSON 帧，可选 TLS。"""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        ssl_object: ssl.SSLObject | None = None,
    ) -> None:
        """保存流读写器与底层 TLS 对象。"""
        self._reader = reader
        self._writer = writer
        self._ssl_object = ssl_object

    async def send(self, data: str) -> None:
        """写入一帧并追加换行；`drain()` 负责背压。"""

        self._writer.write(data.encode("utf-8") + b"\n")
        await self._writer.drain()

    async def recv(self) -> str | None:
        """读一行（一帧）；EOF 返回 None；读取上限由 open_connection 的 limit 控制。"""

        raw = await self._reader.readline()
        if not raw:
            return None
        return raw.rstrip(b"\r\n").decode("utf-8")

    async def close(self) -> None:
        """关闭写端并尽量等待 TLS/连接收尾；收尾异常不阻断上层清理。"""

        self._writer.close()
        try:
            await self._writer.wait_closed()
        except Exception:
            pass

    def is_encrypted(self) -> bool:
        """是否运行在 TLS 之上。"""

        return self._ssl_object is not None

    def peer_cert_fingerprint(self) -> str:
        """对端证书 DER 的 sha256（hex）；无证书/读取失败返回空串。"""

        if self._ssl_object is None:
            return ""
        try:
            der = self._ssl_object.getpeercert(binary_form=True)
        except Exception:
            return ""
        return hashlib.sha256(der).hexdigest() if der else ""


def parse_tcp_url(url: str) -> tuple[str, int]:
    """解析 `tcp/ws/wss://host:port`；缺协议补 `tcp://`，缺端口报错。"""

    text = str(url or "").strip()
    if "://" not in text:
        text = f"tcp://{text}"
    parsed = urlparse(text)
    if parsed.scheme not in ("tcp", "ws", "wss"):
        raise ValueError(f"不支持的传输协议：{parsed.scheme}")
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port
    if port is None:
        raise ValueError("URL 缺少端口")
    return host, int(port)


async def connect_tcp(
    url: str, *, tls: TlsConfig | None = None
) -> TcpTransport:
    """A2L 主动外连 TCP；给了 `tls` 就走 TLS，并用 `server_name` 做 SNI/校验。"""

    host, port = parse_tcp_url(url)
    context = _client_context(tls) if tls is not None else None
    reader, writer = await asyncio.open_connection(
        host,
        port,
        limit=MAX_FRAME_BYTES + 1,
        ssl=context,
        server_hostname=(
            (tls.server_name or host) if context is not None else None
        ),
    )
    ssl_object = writer.get_extra_info("ssl_object") if context else None
    return TcpTransport(reader, writer, ssl_object=ssl_object)


async def start_tcp_server(
    handler: Callable[[TcpTransport], Awaitable[None]],
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    tls: ServerTlsConfig | None = None,
) -> tuple[asyncio.Server, int]:
    """A3 侧监听 TCP/TLS，返回 `(server, 实际端口)`；端口 0 时由系统分配。"""

    context = _server_context(tls) if tls is not None else None

    async def _client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """接受单个连接，包装成 TcpTransport 并交给 handler。"""
        transport = TcpTransport(
            reader,
            writer,
            ssl_object=writer.get_extra_info("ssl_object"),
        )
        try:
            await handler(transport)
        finally:
            await transport.close()

    server = await asyncio.start_server(
        _client,
        host,
        port,
        limit=MAX_FRAME_BYTES + 1,
        ssl=context,
    )
    sockets = server.sockets or []
    actual = int(sockets[0].getsockname()[1]) if sockets else port
    return server, actual
