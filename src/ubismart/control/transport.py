"""兼容层：共享事件传输已下沉到 `ubismart.protocol.event_transport`。

这里只做原样 re-export：

- `EventTransport`：多实例 A3→A2 事件的抽象接口；
- `MemoryEventTransport`：单实例内存实现；
- `RedisStreamEventTransport`：多实例 Redis Streams 实现（按 thread 保序、
  按 `seq` 重放）；
- `build_event_transport` / `DEFAULT_MAXLEN`：按配置构造与流长度上限。

保留此模块是为了不打断既有导入；新代码请直接使用 `event_transport`。
"""

from __future__ import annotations

from ubismart.protocol.event_transport import (
    DEFAULT_MAXLEN,
    EventTransport,
    MemoryEventTransport,
    RedisStreamEventTransport,
    build_event_transport,
)

__all__ = [
    "DEFAULT_MAXLEN",
    "EventTransport",
    "MemoryEventTransport",
    "RedisStreamEventTransport",
    "build_event_transport",
]
