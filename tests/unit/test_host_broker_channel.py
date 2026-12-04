"""A2L 内存通道：握手、请求、暂停、取消、离线。"""

from __future__ import annotations

import asyncio

import pytest

from ubismart.host_broker.client import (
    HostBrokerClient,
    HostBrokerError,
    HostBrokerOffline,
)
from ubismart.host_broker.consent import AutoConsent
from ubismart.host_broker.errors import BrokerOpError
from ubismart.host_broker.lifecycle import BrokerLifecycle
from ubismart.host_broker.op_journal import OP_FINISHED, OpJournal
from ubismart.host_broker.policy import GrantStore
from ubismart.host_broker.protocol import (
    A2L_PAUSED,
    CANCELLED,
    GRANT_RATE_LIMITED,
    GRANT_REQUIRED,
    GRANT_USED,
    OP_NOT_ENABLED_IN_PHASE1,
    OP_UNCERTAIN,
    PROTOCOL_VERSION,
    UNAUTHENTICATED,
    decode_frame,
    encode_frame,
    make_hello,
    make_request,
    make_response,
)
from ubismart.host_broker.server import HostBrokerServer
from ubismart.host_broker.transport import memory_transport_pair


def _workspace() -> dict[str, str]:
    """构造一个 host 工作区引用字典（id / kind / root_handle）。"""
    return {"workspace_id": "ws-1", "kind": "host", "root_handle": "h-1"}


def test_handshake_request_and_journal(tmp_path) -> None:
    """握手返回协议版本与安全档位；请求执行后写入 journal 且标记完成。"""

    async def scenario() -> None:
        """驱动一次完整连接、请求与优雅关闭流程。"""
        client_t, server_t = memory_transport_pair()
        lifecycle = BrokerLifecycle(tmp_path / "a2l.lock", client_id="c-1")
        assert lifecycle.start() is True
        journal = OpJournal(tmp_path / "ops.sqlite3")
        seen = []

        async def handler(frame):
            """记录收到的帧并回显 kind/payload 的通用 handler。"""
            seen.append(frame)
            return make_response(
                frame, data={"kind": frame.kind, "payload": frame.payload}
            )

        server = HostBrokerServer(
            server_t,
            broker_id="b-1",
            handler=handler,
            journal=journal,
            lifecycle=lifecycle,
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(
            client_t, client_id="c-1", heartbeat_s=0.1, request_timeout_s=2
        )
        hello = await client.connect(timeout=2)
        assert hello.meta["security_tier"] == "lowpriv"
        assert hello.meta["protocol_version"] == PROTOCOL_VERSION

        response = await client.request(
            "host.read_text",
            workspace=_workspace(),
            payload={"path": "a.py"},
            op_id="op-1",
        )
        assert response.status == "ok"
        assert response.data["kind"] == "host.read_text"
        assert seen and seen[0].op_id == "op-1"
        record = journal.get("op-1")
        assert record is not None and record.status == OP_FINISHED

        await server.shutdown()
        await client.close()
        await server_task
        lifecycle.stop()

    asyncio.run(scenario())


def test_hello_nonce_replay_is_rejected(tmp_path) -> None:
    """同一 nonce 的 hello 重放第二次被拒，错误码为未认证。"""

    async def scenario() -> None:
        """驱动一次连接并重发相同 nonce 验证重放防护。"""
        client_t, server_t = memory_transport_pair()
        server = HostBrokerServer(server_t, broker_id="b-1")
        server_task = asyncio.create_task(server.run())
        hello = make_hello("c-1", a2l_id="b-1", nonce="nonce-1")
        await client_t.send(encode_frame(hello))
        first = decode_frame(await asyncio.wait_for(client_t.recv(), 2))
        assert first.type == "hello_ok"

        await client_t.send(encode_frame(hello))
        second = decode_frame(await asyncio.wait_for(client_t.recv(), 2))
        assert second.error_code == UNAUTHENTICATED
        assert "重放" in second.error

        await server.shutdown()
        await server_task

    asyncio.run(scenario())


def test_hello_requires_encryption_and_matching_identity(tmp_path) -> None:
    """开启加密要求后，未加密或身份不一致的握手都被拒绝（fail-closed）。"""

    async def scenario() -> None:
        """先验证正常加密握手，再用明文传输验证被拒。"""
        client_t, server_t = memory_transport_pair(
            client_peer={"encrypted": "1", "fingerprint": "a2l-fp"},
            server_peer={"encrypted": "1", "fingerprint": "a3-fp"},
        )
        server = HostBrokerServer(
            server_t,
            broker_id="b-1",
            device_fingerprint="a2l-fp",
            require_encrypted=True,
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(
            client_t,
            client_id="c-1",
            a2l_id="b-1",
            server_fingerprint="a3-fp",
            device_fingerprint="a2l-fp",
            require_encrypted=True,
            heartbeat_s=0.1,
        )
        hello = await client.connect(timeout=2)
        assert hello.meta["a2l_id"] == "b-1"
        assert hello.meta["device_fingerprint"] == "a2l-fp"

        await client.close()
        await server.shutdown()
        await server_task

        plain_client, plain_server = memory_transport_pair()
        strict = HostBrokerServer(
            plain_server, broker_id="b-1", require_encrypted=True
        )
        strict_task = asyncio.create_task(strict.run())
        await plain_client.send(
            encode_frame(make_hello("c-1", a2l_id="b-1", nonce="n-2"))
        )
        rejected = decode_frame(await asyncio.wait_for(plain_client.recv(), 2))
        assert rejected.error_code == UNAUTHENTICATED
        assert "加密" in rejected.error
        await strict.shutdown()
        await strict_task

    asyncio.run(scenario())


def test_grant_one_shot_rate_limit_and_disconnect_revoke(tmp_path) -> None:
    """一次性授权用后即废、授权频率受限、服务端关闭时授权被撤销。"""

    async def scenario() -> None:
        """驱动授权、一次性消费、频率限制与关闭撤销流程。"""
        client_t, server_t = memory_transport_pair()
        grants = GrantStore()
        server = HostBrokerServer(
            server_t,
            broker_id="b-1",
            grants=grants,
            consent=AutoConsent(True),
            grant_rate_limit_s=60,
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(
            client_t, client_id="c-1", heartbeat_s=0.1, request_timeout_s=2
        )
        await client.connect(timeout=2)

        granted = await client.request_grant(
            scope=[str(tmp_path)],
            verbs=["read"],
            reason="one shot",
            one_shot=True,
        )
        assert granted.type == "grant.granted"
        assert granted.payload["one_shot"] is True
        grant_id = granted.grant_id

        first = await client.request(
            "host.health",
            workspace=_workspace(),
            op_id="op-one-1",
            grant_id=grant_id,
        )
        assert first.status == "ok"
        second = await client.request(
            "host.health",
            workspace=_workspace(),
            op_id="op-one-2",
            grant_id=grant_id,
        )
        assert second.error_code == GRANT_USED

        limited = await client.request_grant(
            scope=[str(tmp_path)], verbs=["read"], reason="too fast"
        )
        assert limited.error_code == GRANT_RATE_LIMITED

        await server.shutdown()
        assert grants.get(grant_id) is None
        await client.close()
        await server_task

    asyncio.run(scenario())


def test_identity_mismatch_fails_closed(tmp_path) -> None:
    """服务端指纹不匹配时客户端握手失败（fail-closed）。"""

    async def scenario() -> None:
        """用错误的服务端指纹连接并断言抛 HostBrokerError。"""
        client_t, server_t = memory_transport_pair(
            client_peer={"encrypted": "1", "fingerprint": "a2l-fp"},
            server_peer={"encrypted": "1", "fingerprint": "a3-fp"},
        )
        server = HostBrokerServer(
            server_t,
            broker_id="b-1",
            device_fingerprint="a2l-fp",
            require_encrypted=True,
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(
            client_t,
            client_id="c-1",
            a2l_id="b-1",
            server_fingerprint="wrong-a3-fp",
            device_fingerprint="a2l-fp",
            require_encrypted=True,
            heartbeat_s=0.1,
        )
        with pytest.raises(HostBrokerError):
            await client.connect(timeout=2)
        await client.close()
        await server.shutdown()
        await server_task

    asyncio.run(scenario())


def test_unauthenticated_request_is_rejected(tmp_path) -> None:
    """未握手直接发请求返回未认证错误。"""

    async def scenario() -> None:
        """跳过握手直接发送请求，验证被拒。"""
        client_t, server_t = memory_transport_pair()
        server = HostBrokerServer(server_t, broker_id="b-1")
        server_task = asyncio.create_task(server.run())
        request = make_request(
            "host.health", op_id="op-1", workspace=_workspace()
        )
        await client_t.send(encode_frame(request))
        raw = await asyncio.wait_for(client_t.recv(), timeout=2)
        assert raw is not None
        response = decode_frame(raw)
        assert response.error_code == UNAUTHENTICATED
        await server.shutdown()
        await server_task

    asyncio.run(scenario())


def test_paused_server_rejects_requests(tmp_path) -> None:
    """暂停期间请求被拒，恢复后放行，说明暂停是生命周期级开关。"""

    async def scenario() -> None:
        """驱动暂停、拒绝、恢复、放行流程。"""
        client_t, server_t = memory_transport_pair()
        lifecycle = BrokerLifecycle(tmp_path / "a2l.lock")
        lifecycle.start()
        server = HostBrokerServer(
            server_t, broker_id="b-1", lifecycle=lifecycle
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(client_t, client_id="c-1", heartbeat_s=0.1)
        await client.connect(timeout=2)

        lifecycle.pause()
        response = await client.request(
            "host.health", workspace=_workspace(), op_id="op-paused"
        )
        assert response.error_code == A2L_PAUSED

        lifecycle.resume()
        response = await client.request(
            "host.health", workspace=_workspace(), op_id="op-running"
        )
        assert response.status == "ok"

        await server.shutdown()
        await client.close()
        await server_task
        lifecycle.stop()

    asyncio.run(scenario())


def test_unknown_or_write_op_is_not_enabled(tmp_path) -> None:
    """第 1 期仅开放只读操作，写操作返回「未启用」。"""

    async def scenario() -> None:
        """请求写操作并断言返回未启用错误码。"""
        client_t, server_t = memory_transport_pair()
        server = HostBrokerServer(server_t, broker_id="b-1")
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(client_t, client_id="c-1", heartbeat_s=0.1)
        await client.connect(timeout=2)

        response = await client.request(
            "host.write_bytes", workspace=_workspace(), op_id="op-write"
        )
        assert response.error_code == OP_NOT_ENABLED_IN_PHASE1

        await server.shutdown()
        await client.close()
        await server_task

    asyncio.run(scenario())


def test_cancel_produces_cancelled_response(tmp_path) -> None:
    """进行中的请求被 cancel 后返回 cancelled 状态与对应错误码。"""

    async def scenario() -> None:
        """启动一个挂起请求并用 cancel 中断它。"""
        client_t, server_t = memory_transport_pair()
        started = asyncio.Event()

        async def handler(frame):
            """挂起型 handler：置 started 事件后长睡眠，等待被取消。"""
            started.set()
            await asyncio.sleep(30)
            return make_response(frame)

        server = HostBrokerServer(
            server_t, broker_id="b-1", handler=handler
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(
            client_t, client_id="c-1", heartbeat_s=0.1, request_timeout_s=5
        )
        await client.connect(timeout=2)

        task = asyncio.create_task(
            client.request(
                "host.read_text",
                workspace=_workspace(),
                payload={"path": "a.py"},
                op_id="op-cancel",
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        await client.cancel("op-cancel")
        response = await asyncio.wait_for(task, timeout=2)
        assert response.status == "cancelled"
        assert response.error_code == CANCELLED

        await server.shutdown()
        await client.close()
        await server_task

    asyncio.run(scenario())


def test_grant_request_uses_local_consent(tmp_path) -> None:
    """授权请求经本地同意后签发 grant 并登记到 GrantStore。"""

    async def scenario() -> None:
        """以 AutoConsent(True) 请求授权并断言已签发。"""
        client_t, server_t = memory_transport_pair()
        grants = GrantStore()
        server = HostBrokerServer(
            server_t,
            broker_id="b-1",
            grants=grants,
            consent=AutoConsent(True),
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(client_t, client_id="c-1", heartbeat_s=0.1)
        await client.connect(timeout=2)

        frame = await client.request_grant(
            scope=[str(tmp_path)], verbs=["read"], reason="test"
        )
        assert frame.type == "grant.granted"
        assert frame.grant_id
        assert grants.get(frame.grant_id) is not None

        await server.shutdown()
        await client.close()
        await server_task

    asyncio.run(scenario())


def test_grant_request_can_be_denied(tmp_path) -> None:
    """本地同意拒绝时返回 grant.denied，且不登记任何授权。"""

    async def scenario() -> None:
        """以 AutoConsent(False) 请求授权并断言被拒。"""
        client_t, server_t = memory_transport_pair()
        grants = GrantStore()
        server = HostBrokerServer(
            server_t,
            broker_id="b-1",
            grants=grants,
            consent=AutoConsent(False),
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(client_t, client_id="c-1", heartbeat_s=0.1)
        await client.connect(timeout=2)

        frame = await client.request_grant(
            scope=[str(tmp_path)], verbs=["read"], reason="test"
        )
        assert frame.type == "grant.denied"
        assert grants.active() == []

        await server.shutdown()
        await client.close()
        await server_task

    asyncio.run(scenario())


def test_server_shutdown_marks_client_offline(tmp_path) -> None:
    """服务端关闭后客户端转为离线，后续请求抛 HostBrokerOffline。"""

    async def scenario() -> None:
        """连接后关闭服务端并等待客户端切换为离线。"""
        client_t, server_t = memory_transport_pair()
        server = HostBrokerServer(server_t, broker_id="b-1")
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(client_t, client_id="c-1", heartbeat_s=0.1)
        await client.connect(timeout=2)
        assert client.is_online is True

        await server.shutdown()
        await server_task
        for _ in range(20):
            if not client.is_online:
                break
            await asyncio.sleep(0.01)
        assert client.is_online is False
        with pytest.raises(HostBrokerOffline):
            await client.request("host.health", op_id="op-offline")
        await client.close()

    asyncio.run(scenario())


def test_non_idempotent_op_is_never_replayed(tmp_path) -> None:
    """非幂等操作重复 op_id 不重放，返回结果不确定并只执行一次。"""

    async def scenario() -> None:
        """同一写操作 op_id 连发两次并断言只执行一次。"""
        client_t, server_t = memory_transport_pair()
        journal = OpJournal(tmp_path / "ops.sqlite3")
        calls: list[str] = []

        async def handler(frame):
            """记录每次执行的 op_id 并返回写成功结果。"""
            calls.append(frame.op_id)
            return make_response(frame, data={"written": True})

        server = HostBrokerServer(
            server_t,
            broker_id="b-1",
            handler=handler,
            journal=journal,
            allowed_ops=frozenset({"host.write_text"}),
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(client_t, client_id="c-1", heartbeat_s=0.1)
        await client.connect(timeout=2)

        first = await client.request(
            "host.write_text",
            workspace=_workspace(),
            payload={"path": "a.txt", "text": "x"},
            op_id="op-write",
        )
        assert first.status == "ok"

        second = await client.request(
            "host.write_text",
            workspace=_workspace(),
            payload={"path": "a.txt", "text": "x"},
            op_id="op-write",
        )
        assert second.error_code == OP_UNCERTAIN
        assert calls == ["op-write"]
        assert journal.get("op-write").status == OP_FINISHED

        await server.shutdown()
        await client.close()
        await server_task

    asyncio.run(scenario())


def test_pre_execution_denial_discards_journal(tmp_path) -> None:
    """执行前被拒（需授权）不写 journal，避免误记为已执行。"""

    async def scenario() -> None:
        """handler 抛授权错误并断言 journal 无记录。"""
        client_t, server_t = memory_transport_pair()
        journal = OpJournal(tmp_path / "ops.sqlite3")

        async def handler(frame):
            """执行前拒绝：直接抛出 GRANT_REQUIRED。"""
            raise BrokerOpError(GRANT_REQUIRED, "需要本地授权")

        server = HostBrokerServer(
            server_t,
            broker_id="b-1",
            handler=handler,
            journal=journal,
            allowed_ops=frozenset({"host.write_text"}),
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(client_t, client_id="c-1", heartbeat_s=0.1)
        await client.connect(timeout=2)

        response = await client.request(
            "host.write_text",
            workspace=_workspace(),
            payload={"path": "a.txt", "text": "x"},
            op_id="op-write",
        )
        assert response.error_code == GRANT_REQUIRED
        assert journal.get("op-write") is None

        await server.shutdown()
        await client.close()
        await server_task

    asyncio.run(scenario())


def test_hello_carries_device_attestation(tmp_path) -> None:
    """hello 携带软件密钥设备证明，可被服务端验签。"""
    from ubismart.host_broker.attestation import (
        SoftwareKeyIdentity,
        verify_evidence,
    )

    async def scenario() -> None:
        """连接并验证 attestation 元数据与签名有效性。"""
        client_t, server_t = memory_transport_pair()
        identity = SoftwareKeyIdentity(tmp_path / "device.key")
        server = HostBrokerServer(
            server_t,
            broker_id="b-1",
            device_fingerprint="a2l-fp",
            device_identity=identity,
        )
        server_task = asyncio.create_task(server.run())
        client = HostBrokerClient(
            client_t,
            client_id="c-1",
            a2l_id="b-1",
            device_fingerprint="a2l-fp",
            heartbeat_s=0.1,
        )
        hello = await client.connect(timeout=2)
        meta = dict(hello.meta or {})
        assert meta["attestation_kind"] == "software-ed25519"
        assert meta["attestation_nonce"] == client.hello_nonce
        verify_evidence(
            kind=meta["attestation_kind"],
            public_key_b64=meta["device_public_key"],
            message=f"{client.hello_nonce}:b-1",
            signature_b64=meta["attestation_signature"],
        )

        await client.close()
        await server.shutdown()
        await server_task

    asyncio.run(scenario())
