"""run 级文件内容缓存（带 LRU 与字节上限）。

`SandboxFs` 只需要一个 Mapping：`get` / `[]=` / `pop` / `clear`。
普通 dict 在长会话/大仓库里会无限增长；这里按字节数做 LRU 驱逐，
并记录命中率，供 run_end 指标使用。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Iterator, MutableMapping


class ReadCache(MutableMapping[str, bytes]):
    """run 级只读内容缓存。

    tools 节点会把同一条消息里的多个只读工具并发执行（file_read /
    memory_search 等），它们共享同一个实例。`OrderedDict` 的单个操作受 GIL
    保护，但「先检查再 popitem」这类复合操作会竞态 —— 不加锁时并发驱逐可能
    抛 KeyError，字节计数也会漂移。
    """

    def __init__(self, max_bytes: int = 64 * 1024 * 1024) -> None:
        """`max_bytes<=0` 表示禁用缓存（任何写入都被忽略）。"""
        self.max_bytes = max(0, int(max_bytes or 0))
        self._data: OrderedDict[str, bytes] = OrderedDict()
        self._bytes = 0
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self._lock = threading.RLock()

    def _drop(self, key: str) -> None:
        """移除键并同步扣减字节计数；不存在时无操作。"""
        value = self._data.pop(key, None)
        if value is not None:
            self._bytes = max(0, self._bytes - len(value))

    def __getitem__(self, key: str) -> bytes:
        """命中则刷新 LRU 顺序并计一次 hit；未命中抛 `KeyError`。"""
        with self._lock:
            value = self._data[key]
            self._data.move_to_end(key)
            self.hits += 1
            return value

    def get(self, key: str, default: bytes | None = None) -> bytes | None:
        """命中则刷新 LRU 并返回；未命中返回 `default` 并计一次 miss。"""
        with self._lock:
            if key in self._data:
                self.hits += 1
                self._data.move_to_end(key)
                return self._data[key]
            self.misses += 1
            return default

    def __setitem__(self, key: str, value: bytes) -> None:
        """写入并按字节做 LRU 驱逐；超过总上限的单值直接不缓存。"""
        # 超上限的单值连"驱逐到只剩它"都放不下，缓存它只会立刻再被驱逐。
        if self.max_bytes <= 0 or len(value) > self.max_bytes:
            return
        with self._lock:
            if key in self._data:
                self._drop(key)
            while self._data and self._bytes + len(value) > self.max_bytes:
                _oldest, old_value = self._data.popitem(last=False)
                self.evictions += 1
                self._bytes = max(0, self._bytes - len(old_value))
            self._data[key] = value
            self._bytes += len(value)

    def __delitem__(self, key: str) -> None:
        """删除键；不存在时抛 `KeyError`（与 dict 语义一致）。"""
        with self._lock:
            self._drop(key)
            del self._data[key]

    def __iter__(self) -> Iterator[str]:
        """返回键快照的迭代器，避免迭代期间被其他线程修改而报错。"""
        # 返回快照，避免调用方迭代时别的线程修改字典。
        with self._lock:
            return iter(list(self._data))

    def __len__(self) -> int:
        """当前缓存条目数（非字节数）。"""
        with self._lock:
            return len(self._data)

    def pop(self, key: str, default: bytes | None = None):  # type: ignore[override]
        """弹出键并扣减字节；不存在时返回 `default`。"""
        with self._lock:
            if key not in self._data:
                return default
            value = self._data.pop(key)
            self._bytes = max(0, self._bytes - len(value))
            return value

    def clear(self) -> None:
        """清空全部条目；命中/驱逐计数保留，用于 run_end 统计。"""
        with self._lock:
            self._data.clear()
            self._bytes = 0

    @property
    def size_bytes(self) -> int:
        """当前缓存占用的字节数。"""
        with self._lock:
            return self._bytes

    def snapshot(self) -> dict[str, int]:
        """导出条目数、字节用量、命中率与驱逐次数。"""
        with self._lock:
            total = self.hits + self.misses
            return {
                "entries": len(self._data),
                "bytes": self._bytes,
                "max_bytes": self.max_bytes,
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate_percent": (
                    int(self.hits * 100 / total) if total else 0
                ),
                "evictions": self.evictions,
            }
