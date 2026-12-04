"""Phase B1：SecretProvider 两档与事件传输适配器。"""

from __future__ import annotations

import pytest

from ubismart.config import Settings
from ubismart.control.secrets import (
    KeyringSecretProvider,
    SystemdCredsSecretProvider,
    build_secret_provider,
)
from ubismart.control.transport import (
    MemoryEventTransport,
    RedisStreamEventTransport,
)
from ubismart.platform.secrets_store import SecretStoreUnavailable


def test_keyring_provider_delegates_to_store(monkeypatch) -> None:
    """Keyring 提供方把 get/set/delete 委托给底层 store，并按 service 前缀隔离。"""
    data: dict[str, str] = {}

    class FakeStore:
        """密钥 store 桩：用 dict 按 service:name 存取。"""

        def __init__(self, service: str = "coding-agent") -> None:
            """保存服务名前缀。"""
            self.service = service

        def get(self, name: str) -> str:
            """按 service:name 读取，缺失返回空串。"""
            return data.get(f"{self.service}:{name}", "")

        def set(self, name: str, value: str) -> None:
            """按 service:name 写入。"""
            data[f"{self.service}:{name}"] = value

        def delete(self, name: str) -> None:
            """删除 service:name。"""
            data.pop(f"{self.service}:{name}", None)

        def has(self, name: str) -> bool:
            """是否存在非空值。"""
            return bool(self.get(name))

    monkeypatch.setattr(
        "ubismart.control.secrets.SecretStore", FakeStore
    )
    provider = KeyringSecretProvider("coding-agent:alice")
    provider.set("deepseek", "sk-test")
    assert provider.get("deepseek") == "sk-test"
    assert provider.has("deepseek")
    provider.delete("deepseek")
    assert provider.get("deepseek") == ""


def test_systemd_creds_provider_is_read_only(tmp_path) -> None:
    """systemd creds 提供方只读：可读可查，写/删抛 SecretStoreUnavailable。"""
    (tmp_path / "deepseek").write_text("sk-systemd\n", encoding="utf-8")
    provider = SystemdCredsSecretProvider(tmp_path)
    assert provider.get("deepseek") == "sk-systemd"
    assert provider.has("deepseek")
    assert provider.get("missing") == ""
    with pytest.raises(SecretStoreUnavailable):
        provider.set("deepseek", "new")
    with pytest.raises(SecretStoreUnavailable):
        provider.delete("deepseek")


def test_build_secret_provider_selects_tier(tmp_path, monkeypatch) -> None:
    """按配置选择密钥档位：auto 走 systemd，显式 keyring/systemd 对应实现。"""
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    provider = build_secret_provider(
        Settings(_env_file=None, secret_provider="auto")
    )
    assert isinstance(provider, SystemdCredsSecretProvider)

    provider = build_secret_provider(
        Settings(_env_file=None, secret_provider="keyring")
    )
    assert isinstance(provider, KeyringSecretProvider)

    provider = build_secret_provider(
        Settings(_env_file=None, secret_provider="systemd")
    )
    assert isinstance(provider, SystemdCredsSecretProvider)


def test_memory_transport_replays_by_seq() -> None:
    """内存传输按 seq 重放，支持 after/limit 与 maxlen 裁剪。"""
    transport = MemoryEventTransport(maxlen=4)
    for seq in (1, 2, 3):
        transport.publish("t1", seq, f"e{seq}")
    assert transport.replay("t1") == [(1, "e1"), (2, "e2"), (3, "e3")]
    assert transport.replay("t1", after=1) == [(2, "e2"), (3, "e3")]
    assert transport.replay("t1", after=0, limit=1) == [(1, "e1")]
    assert transport.replay("other") == []
    assert transport.latest_seq("t1") == 3
    transport.publish("t1", 4, "e4")
    transport.publish("t1", 5, "e5")
    assert transport.replay("t1")[0] == (2, "e2")
    assert transport.latest_seq("t1") == 5
    transport.close()


class FakeRedis:
    """Redis 桩：用内存 dict 模拟 stream 的 xadd/xrange/xrevrange。"""

    def __init__(self) -> None:
        """初始化行表与过期记录。"""
        self.rows: dict[str, list[tuple[str, dict]]] = {}
        self.expires: list[tuple[str, int]] = []

    def xadd(self, key, fields, maxlen=None, approximate=True):
        """追加并返回自增 id，忽略 maxlen/approximate。"""
        self.rows.setdefault(key, []).append((str(len(self.rows[key]) + 1), fields))
        return self.rows[key][-1][0]

    def xrange(self, key, min="-", max="+"):
        """返回 key 下全部 (id, fields)。"""
        return list(self.rows.get(key, []))

    def xrevrange(self, key, max="+", min="-", count=1):
        """返回末尾 count 条（模拟倒序取）。"""
        return list(self.rows.get(key, []))[-count:]

    def expire(self, key, ttl):
        """记录 (key, ttl) 过期设置。"""
        self.expires.append((key, ttl))

    def close(self):
        """关闭连接，桩无操作。"""
        pass


def test_redis_stream_transport_publishes_and_replays() -> None:
    """Redis stream 传输发布后可重放，支持 after/limit 并设置过期。"""
    redis = FakeRedis()
    transport = RedisStreamEventTransport(
        client=redis, prefix="test:events", ttl_s=60
    )
    transport.publish("t1", 1, "e1")
    transport.publish("t1", 2, "e2")
    assert transport.replay("t1") == [(1, "e1"), (2, "e2")]
    assert transport.replay("t1", after=1) == [(2, "e2")]
    assert transport.replay("t1", after=0, limit=1) == [(1, "e1")]
    assert transport.latest_seq("t1") == 2
    assert redis.expires
    transport.close()


def test_redis_transport_two_instances_share_stream() -> None:
    """模拟两个 A2 实例：各自按 seq 重放完整事件流。"""
    shared = FakeRedis()
    first = RedisStreamEventTransport(
        client=shared, prefix="test:events", ttl_s=60
    )
    second = RedisStreamEventTransport(
        client=shared, prefix="test:events", ttl_s=60
    )
    first.publish("t1", 1, "e1")
    first.publish("t1", 2, "e2")
    assert second.replay("t1", after=1) == [(2, "e2")]
    assert second.latest_seq("t1") == 2
    second.publish("t1", 3, "e3")
    assert first.replay("t1", after=2) == [(3, "e3")]
