"""按任务复杂度与历史用量选择 worker 模型层级。

现有配置已经把 explore/review 默认指向便宜模型、重试升级到主模型。
这里补的是**首轮高风险 implement**：多目录写范围、顺序波次、长目标或
无界分支时，直接用强模型，避免先失败一轮再升级。

历史样本来自 `Estimator` 的 `task_type × role` 分桶；只有样本足够且
p90 token / 墙钟或失败率达到门槛才升级。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# 只有具备回退 runner 的角色才参与升级；document/author 保持配置模型。
_ESCALATABLE_ROLES = frozenset({"explore", "review", "implement"})

_ROLE_P90_TOKENS = {
    "explore": 12_000,
    "review": 12_000,
    "implement": 24_000,
}
_ROLE_P90_WALL_MS = {
    "explore": 120_000,
    "review": 120_000,
    "implement": 240_000,
}
_FAILURE_RATE = 0.34


@dataclass(frozen=True, slots=True)
class EscalationDecision:
    """是否把该任务升级到更强模型，以及触发原因与风险分。"""

    escalate: bool
    reason: str = ""
    risk: int = 0


def _top_dir(scope: str) -> str:
    """取 write_scope 的顶层目录，用于统计跨目录数量（判断 implement 风险）。"""
    text = str(scope or "").strip().replace("\\", "/").lstrip("./")
    return text.split("/", 1)[0] if text else ""


def _as_int(value: Any) -> int:
    """把任意值转为非负整数；非法值归零。"""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _percentile(values: list[int], fraction: float) -> int:
    """线性插值分位数；空样本返回 0，交由调用方跳过阈值判断。"""
    if not values:
        return 0
    ordered = sorted(values)
    position = (len(ordered) - 1) * min(max(fraction, 0.0), 1.0)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return int(ordered[lower] * (1 - weight) + ordered[upper] * weight)


def _history_tokens(sample: Mapping[str, Any]) -> int:
    """一条历史样本的输入+输出 token 总量。"""
    return _as_int(sample.get("input_tokens")) + _as_int(
        sample.get("output_tokens")
    )


def _history_wall_ms(sample: Mapping[str, Any]) -> int:
    """一条历史样本的墙钟毫秒；缺 duration 时退化为 llm+tool 之和。"""
    duration = _as_int(sample.get("duration_ms"))
    if duration > 0:
        return duration
    return _as_int(sample.get("llm_ms")) + _as_int(sample.get("tool_ms"))


def should_escalate(
    task: Mapping[str, Any],
    *,
    attempt: int = 1,
    history: Iterable[Mapping[str, Any]] = (),
    task_type: str = "",
    min_samples: int = 10,
) -> EscalationDecision:
    """决定首轮是否直接升级到强模型（避免先失败一轮再升级）。

    判定分两层：先看任务自身风险（implement 的多目录 scope、无界分支等，
    风险分 ≥3 即升级）；再看同 role/`task_type` 的历史，样本足够且 p90
    token/墙钟或失败率超阈值时升级。`attempt>1` 的重试也升级。

    历史判据需要 **10 条**样本：5 条样本的 p90 几乎是最大值，噪声大，
    容易把一次偶发长任务当成常态而误升级。长 goal、多 acceptance 这类
    描述性信号不再计风险分 —— 它们不代表执行复杂度。
    """
    role = str(task.get("role") or "")
    if attempt > 1:
        return EscalationDecision(True, "retry", 0)
    if role not in _ESCALATABLE_ROLES:
        return EscalationDecision(False, "", 0)

    risk = 0
    reasons: list[str] = []
    if role == "implement":
        scopes = [str(item) for item in (task.get("write_scope") or [])]
        top_dirs = {_top_dir(scope) for scope in scopes if _top_dir(scope)}
        if len(top_dirs) >= 2:
            risk += 2
            reasons.append("multi-dir-scope")
        if len(scopes) >= 3:
            risk += 1
            reasons.append("many-scopes")
        if len(task.get("inputs") or []) >= 4:
            risk += 1
            reasons.append("many-inputs")
        if _as_int(task.get("stage")) > 0:
            risk += 1
            reasons.append("sequential-wave")
        if str(task.get("branching") or "none") == "unbounded":
            risk += 2
            reasons.append("unbounded")
        if risk >= 3:
            return EscalationDecision(
                True, "high-risk:" + ",".join(reasons), risk
            )

    samples = [
        item
        for item in history
        if isinstance(item, dict)
        and str(item.get("role") or "") == role
        and (
            not task_type
            or not str(item.get("task_type") or "")
            or str(item.get("task_type") or "") == task_type
        )
    ]
    if len(samples) >= max(1, int(min_samples)):
        tokens = [_history_tokens(item) for item in samples]
        walls = [_history_wall_ms(item) for item in samples]
        failures = sum(
            1
            for item in samples
            if str(item.get("status") or "")
            in {"failed", "blocked", "cancelled"}
        )
        p90_tokens = _percentile(tokens, 0.9)
        p90_wall = _percentile(walls, 0.9)
        failure_rate = failures / len(samples)
        if p90_tokens >= _ROLE_P90_TOKENS.get(role, 24_000):
            return EscalationDecision(
                True, f"history-p90-tokens:{p90_tokens}", risk
            )
        if p90_wall >= _ROLE_P90_WALL_MS.get(role, 240_000):
            return EscalationDecision(
                True, f"history-p90-wall:{p90_wall}", risk
            )
        if failure_rate >= _FAILURE_RATE:
            return EscalationDecision(
                True, f"history-failure-rate:{failure_rate:.2f}", risk
            )
    return EscalationDecision(False, "", risk)
