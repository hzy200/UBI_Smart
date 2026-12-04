"""固定窗口限流：内存版与 Redis 共享版。"""

from __future__ import annotations

from ubismart.web.middleware import (
    FixedWindowRateLimiter,
    RedisFixedWindowRateLimiter,
)


class _Redis:
    """Redis 桩：内存计数与 TTL，可注入连接失败。"""

    def __init__(self) -> None:
        """初始化计数、TTL 与失败开关。"""
        self.counts: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.fail = False

    def incr(self, key: str) -> int:
        """自增计数；fail 时抛 ConnectionError。"""
        if self.fail:
            raise ConnectionError("down")
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    def expire(self, key: str, seconds: int) -> bool:
        """记录过期秒数并返回成功。"""
        self.ttls[key] = seconds
        return True

    def ttl(self, key: str) -> int:
        """返回记录的 TTL；fail 时抛 ConnectionError。"""
        if self.fail:
            raise ConnectionError("down")
        return self.ttls.get(key, -1)


def test_memory_limiter_window_and_retry() -> None:
    """内存限流按分钟窗口计数，超限给 retry_after，下一窗口恢复。"""
    limiter = FixedWindowRateLimiter(per_minute=2)
    assert limiter.allow("a", now=0.0)
    assert limiter.allow("a", now=1.0)
    assert not limiter.allow("a", now=2.0)
    assert limiter.retry_after("a", now=2.0) >= 58
    # 下一个窗口恢复
    assert limiter.allow("a", now=61.0)
    assert limiter.retry_after("missing", now=0.0) == 0


def test_redis_limiter_shared_window() -> None:
    """Redis 限流共享同一计数，跨窗口换新 key，retry_after 与 TTL 一致。"""
    client = _Redis()
    limiter = RedisFixedWindowRateLimiter(
        client, per_minute=2, prefix="p"
    )
    assert limiter.allow("a", now=0.0)
    assert limiter.allow("a", now=1.0)
    assert not limiter.allow("a", now=2.0)
    key = "p:a:0"
    assert client.ttls[key] == 61
    assert limiter.retry_after("a", now=2.0) == 61
    # 下一分钟是新的 Redis key
    assert limiter.allow("a", now=61.0)


def test_redis_limiter_fails_closed() -> None:
    """Redis 不可用时 fail-closed：拒绝放行并给保守重试时间。"""
    client = _Redis()
    client.fail = True
    limiter = RedisFixedWindowRateLimiter(client, per_minute=10)
    assert limiter.allow("a", now=0.0) is False
    assert limiter.retry_after("a", now=0.0) == 60
