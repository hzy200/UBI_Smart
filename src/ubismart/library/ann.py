"""可选的向量索引后端。

默认 `linear`（进程内余弦），不新增依赖；配置 `hnswlib` 时按需导入，
不可用或建索引失败则回退 linear。索引只在内存中缓存，目录仍以
`vectors.json` 为事实源。
"""

from __future__ import annotations

from typing import Any

from ubismart.library.embedding import cosine


class LinearVectorIndex:
    """进程内线性余弦索引：逐条打分排序，零依赖的默认后端。"""

    backend = "linear"

    def __init__(self, entries: list[tuple[int, list[float]]]) -> None:
        """保存 `(全局条目下标, 向量)` 对。

        下标对应 `LibraryStore._load_chunks` 返回列表中的位置，检索结果据此
        回指原 chunk。
        """
        self.entries = entries
        self.size = len(entries)

    def search(
        self, query: list[float], k: int
    ) -> list[tuple[int, float]]:
        """返回前 `k` 个 `(条目下标, 余弦分)`，按分数降序。

        线性扫描全部条目，复杂度 O(size)；`k` 小于 1 时仍返回 1 条，避免
        调用方因空结果误判。
        """
        scores = [
            (index, cosine(query, vector))
            for index, vector in self.entries
        ]
        scores.sort(key=lambda pair: -pair[1])
        return scores[: max(1, int(k))]


class HnswVectorIndex:
    """hnswlib 近似最近邻索引；仅在进程内缓存，`vectors.json` 仍是事实源。"""

    backend = "hnswlib"

    def __init__(
        self, index: Any, labels: list[int], size: int
    ) -> None:
        """包装已建好的 hnswlib 索引；`labels` 与全局条目下标一一对应。"""
        self._index = index
        self._labels = labels
        self.size = size

    def search(
        self, query: list[float], k: int
    ) -> list[tuple[int, float]]:
        """返回 `(条目下标, 余弦分)`；hnswlib 距离是 1-余弦，这里还原成分数。

        `k` 同时受调用方上限与索引规模约束，防止向空索引查询报错。
        """
        labels, distances = self._index.knn_query(
            query, k=min(max(1, int(k)), max(1, self.size))
        )
        results: list[tuple[int, float]] = []
        for label, distance in zip(
            list(labels[0]), list(distances[0]), strict=True
        ):
            results.append((int(label), 1.0 - float(distance)))
        return results


def build_vector_index(
    entries: list[dict[str, Any]],
    *,
    dimension: int,
    backend: str = "linear",
) -> LinearVectorIndex | HnswVectorIndex:
    """按配置构建向量索引，任何失败都回退线性索引。

    只收维度匹配 `dimension` 的条目，避免混入旧 provider 残留向量导致维度
    错位；`hnswlib` 未安装或建索引抛异常时不报错，返回 `LinearVectorIndex`，
    保证向量召回是增强而非检索前提。
    """
    # 维度不匹配的向量直接丢弃；不同 provider 的维度可能不同。
    pairs = [
        (index, list(entry.get("vector") or []))
        for index, entry in enumerate(entries)
        if len(entry.get("vector") or []) == dimension
    ]
    if backend != "hnswlib" or not pairs:
        return LinearVectorIndex(pairs)
    try:
        import hnswlib  # type: ignore[import-not-found]
    except ImportError:
        return LinearVectorIndex(pairs)
    try:
        index = hnswlib.Index(space="cosine", dim=dimension)
        index.init_index(
            max_elements=max(1, len(pairs)),
            ef_construction=200,
            M=16,
        )
        index.add_items(
            [vector for _, vector in pairs],
            [label for label, _ in pairs],
        )
        index.set_ef(max(64, len(pairs) // 10))
    except Exception:  # noqa: BLE001 - ANN 是增强，失败回退线性
        return LinearVectorIndex(pairs)
    return HnswVectorIndex(
        index, [label for label, _ in pairs], len(pairs)
    )
