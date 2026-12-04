"""编排宽度先验的历史校准。

`estimate_parallel_width` 是规则先验。这里把 A/B 评测得到的
direct / orchestrated 样本按仓库规模桶做校准，输出每个桶的编排阈值。
只有样本足够、效果方向一致且超出波动范围时才给出建议；否则保持规则默认。

不依赖 orchestrator/运行时，便于脚本与单测直接使用。
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 与 AGENT_ORCHESTRATOR_MIN_FILES 的默认 30 对齐。
_FILE_BUCKETS: tuple[tuple[int, int, str], ...] = (
    (0, 29, "<30"),
    (30, 99, "30-99"),
    (100, 299, "100-299"),
    (300, 10**9, "300+"),
)
DEFAULT_THRESHOLD = 2


def bucket_for_files(file_count: int) -> str:
    """把文件数映射到校准用的规模桶名（`<30` / `30-99` / `100-299` / `300+`）。"""
    count = max(0, int(file_count or 0))
    for lower, upper, name in _FILE_BUCKETS:
        if lower <= count <= upper:
            return name
    return "300+"


@dataclass(frozen=True, slots=True)
class WidthPrior:
    """按仓库规模桶覆盖编排阈值。"""

    thresholds: dict[str, int] = field(default_factory=dict)
    samples: dict[str, int] = field(default_factory=dict)
    version: int = 1

    def threshold(
        self, file_count: int, *, default: int = DEFAULT_THRESHOLD
    ) -> int:
        """取该规模桶的编排阈值；无校准样本时回退规则默认值，且至少为 1。"""
        value = self.thresholds.get(bucket_for_files(file_count))
        return max(1, int(value if value is not None else default))


def load_prior(path: str | Path | None) -> WidthPrior | None:
    """读取校准文件；路径为空、文件损坏或结构不符时返回 None（退回规则先验）。"""
    if not path:
        return None
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    buckets = payload.get("buckets")
    if not isinstance(buckets, dict):
        return None
    thresholds: dict[str, int] = {}
    samples: dict[str, int] = {}
    for name, item in buckets.items():
        if not isinstance(item, dict):
            continue
        try:
            thresholds[str(name)] = max(1, int(item.get("threshold", 2)))
            samples[str(name)] = max(0, int(item.get("samples", 0)))
        except (TypeError, ValueError):
            continue
    if not thresholds:
        return None
    return WidthPrior(
        thresholds=thresholds,
        samples=samples,
        version=int(payload.get("version", 1) or 1),
    )


def save_prior(path: str | Path, prior: WidthPrior) -> bool:
    """原子写入校准文件；返回是否成功，失败时只报告而不抛异常。"""
    target = Path(path)
    payload = {
        "version": prior.version,
        "buckets": {
            name: {
                "threshold": threshold,
                "samples": prior.samples.get(name, 0),
            }
            for name, threshold in prior.thresholds.items()
        },
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temp.replace(target)
    except OSError:
        return False
    return True


def _median(values: Iterable[float]) -> float:
    """中位数；空集合返回 0.0（调用方据此退回默认而非崩溃）。"""
    items = [float(value) for value in values]
    return float(statistics.median(items)) if items else 0.0


def _median_abs_deviation(values: list[float], center: float) -> float:
    """中位数绝对偏差（MAD），用作判断收益是否超出波动的稳健口径。"""
    return _median([abs(value - center) for value in values])


def _success_rate(pairs: list[dict[str, Any]], key: str) -> float:
    """某臂的成功率；没有样本时按 1.0 处理，避免凭空判成失败。"""
    values = [bool(pair.get(key)) for pair in pairs if key in pair]
    return sum(1 for value in values if value) / len(values) if values else 1.0


def calibrate_bucket(
    pairs: list[dict[str, Any]],
    *,
    min_samples: int = 20,
    min_effect: float = 0.15,
) -> dict[str, Any] | None:
    """比较同一批任务的 direct / orchestrated 两臂。

    `pairs` 每项包含 `direct_wall_ms` / `orch_wall_ms`（必需），
    以及可选的 `direct_tokens` / `orch_tokens` / `direct_ok` / `orch_ok`。

    返回 `{"threshold": 2|3, "samples": n, ...}` 或 None（样本不足/效果
    不显著/方向不一致）。阈值 2 表示“维持规则默认”，3 表示“编排没有
    显示出收益，要求更宽的 DAG 才启用”。
    """
    usable = [
        pair
        for pair in pairs
        if float(pair.get("direct_wall_ms") or 0) > 0
        and float(pair.get("orch_wall_ms") or 0) > 0
    ]
    if len(usable) < max(1, int(min_samples)):
        return None
    ratios = [
        float(pair["orch_wall_ms"]) / float(pair["direct_wall_ms"])
        for pair in usable
    ]
    median_ratio = _median(ratios)
    spread = _median_abs_deviation(ratios, median_ratio)
    token_ratios = [
        float(pair["orch_tokens"]) / float(pair["direct_tokens"])
        for pair in usable
        if float(pair.get("direct_tokens") or 0) > 0
        and float(pair.get("orch_tokens") or 0) >= 0
    ]
    token_ratio = _median(token_ratios) if token_ratios else 0.0
    direct_ok = _success_rate(usable, "direct_ok")
    orch_ok = _success_rate(usable, "orch_ok")

    # 只有中位收益越过阈值、且中位数减去波动仍 < 1 时才判为收益。
    benefit = median_ratio <= 1.0 - min_effect and (
        median_ratio + spread < 1.0
    )
    harm = median_ratio >= 1.0 + min_effect and (
        median_ratio - spread > 1.0
    )
    if benefit and orch_ok + 0.05 < direct_ok:
        # 更快但更容易失败：不在这个桶降低编排门槛。
        benefit = False
        harm = True
    if not benefit and not harm:
        return None
    return {
        "threshold": 2 if benefit else 3,
        "samples": len(usable),
        "wall_ratio": round(median_ratio, 4),
        "wall_spread": round(spread, 4),
        "token_ratio": round(token_ratio, 4),
        "direct_success": round(direct_ok, 4),
        "orch_success": round(orch_ok, 4),
    }


def prior_from_calibrations(
    calibrations: Mapping[str, Mapping[str, Any]],
    *,
    version: int = 1,
) -> WidthPrior:
    """把各桶的校准结果整理成 `WidthPrior`；阈值下限钳到 1，样本数钳到 0。"""
    thresholds: dict[str, int] = {}
    samples: dict[str, int] = {}
    for bucket, item in calibrations.items():
        threshold = int(item.get("threshold", DEFAULT_THRESHOLD))
        thresholds[str(bucket)] = max(1, threshold)
        samples[str(bucket)] = max(0, int(item.get("samples", 0) or 0))
    return WidthPrior(
        thresholds=thresholds, samples=samples, version=version
    )
