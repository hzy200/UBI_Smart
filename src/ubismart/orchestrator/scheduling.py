"""调度器的可复用策略：优先级、限流退避与 token 预算。

从 `scheduler.py` 抽出来的都是**纯状态/纯计算**，不碰事件、日志或文件。
主循环仍然负责何时派发、何时 drain；这些类只回答「能不能派」「要等多久」
「还剩多少预算」。
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from typing import Any

from ubismart.session.recovery import (
    FATAL,
    SEMANTIC,
    classify_failure_text,
)

# 角色默认优先级（越大越先启动）。任务可用 `priority` 覆盖。
ROLE_PRIORITY = {
    # 文档管线：先并行提取，再汇总/撰写/校验。
    "document": 40,
    "vision": 35,
    "implement": 30,
    "test": 20,
    "author": 15,
    "review": 14,
    "explore": 10,
}

# 派发前的 token 预留估计。真实用量在 worker 返回后结算；这里只需要一个
# 保守上界，避免把预算全部押在一个大任务上。
ROLE_TOKEN_RESERVE = {
    "implement": 8_000,
    "document": 6_000,
    "author": 4_000,
    "vision": 3_000,
    "review": 3_000,
    "explore": 2_000,
    "test": 500,
}

# 上表是**准入预留**，不是执行预算：项目指令（最多 24k 字符）本身就可能
# 超过 2k/3k token。worker 的硬上限需要一个独立下限，否则首批任务会在
# 第一次模型响应后就被 budget_exhausted 截断。
ROLE_TOKEN_FLOOR = {
    "implement": 64_000,
    "sub_orchestrator": 64_000,
    "review": 32_000,
    "explore": 32_000,
}

_RATE_LIMIT_HINTS = (
    "429",
    "rate limit",
    "rate_limit",
    "too many requests",
    "quota",
    "overloaded",
)

# 这些失败由任务/环境的前置条件决定，重试同一份输入只会再烧一次预算。
# 只列明确文案；其它失败默认仍可重试，避免把瞬时错误误判成终态。
_NON_RETRYABLE_HINTS = (
    "没有 write_scope",
    "write_scope 外",
    "不是 git 仓库",
    "不是 git 仓库根目录",
    "还没有 HEAD",
    "有未提交改动",
    "worker 未配置",
    "拒绝执行",
)


def aged_priority(base: int, waited_s: float) -> int:
    """等待越久优先级越高，避免高优先级任务把低优先级任务永久饿死。

    每等 10s +1，最多 +20；加完仍低于 implement 的基础优先级（30），
    所以 aging 是防饿死，不是颠覆角色优先级。
    """
    if waited_s <= 0:
        return int(base)
    return int(base) + min(int(waited_s // 10), 20)


def task_priority(task: dict[str, Any]) -> int:
    """任务优先级：显式 `priority` 夹到 [0,100]，否则取角色默认值。"""
    raw = task.get("priority")
    if raw is None:
        return ROLE_PRIORITY.get(str(task.get("role", "")), 10)
    try:
        return max(0, min(int(raw), 100))
    except (TypeError, ValueError):
        return ROLE_PRIORITY.get(str(task.get("role", "")), 10)


def task_token_reserve(task: dict[str, Any]) -> int:
    """派发前为任务预留的 token：优先显式 `max_tokens`，否则角色默认值。"""
    raw = task.get("max_tokens")
    if raw is not None:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return ROLE_TOKEN_RESERVE.get(str(task.get("role", "")), 2_000)


def is_rate_limited(record: dict[str, Any]) -> bool:
    """结果摘要/错误里是否出现限流特征（429、rate limit、quota 等）。"""
    text = (
        f"{record.get('summary', '')} {record.get('error', '')}"
    ).lower()
    return any(hint in text for hint in _RATE_LIMIT_HINTS)


def is_retryable(record: Mapping[str, Any]) -> bool:
    """确定性/语义/致命失败不重试；瞬时、环境与未知失败可重试。

    文本分类与 `session/recovery.py` 同源，避免 orchestrator 维护另一份
    口径而把「上下文超长」「认证失败」这类确定性错误再烧一轮预算。
    """
    text = f"{record.get('summary', '')} {record.get('error', '')}".lower()
    if any(hint in text for hint in _NON_RETRYABLE_HINTS):
        return False
    return classify_failure_text(text) not in {SEMANTIC, FATAL}


def usage_tokens(record: dict[str, Any]) -> int:
    """一条结果的输入+输出 token 总量（统一口径，供预算记账复用）。"""
    return int(record.get("input_tokens") or 0) + int(
        record.get("output_tokens") or 0
    )


TOKEN_EWMA_ALPHA = 0.3


def ewma_usage(
    results: Iterable[Mapping[str, Any]],
    role: str,
    *,
    alpha: float = TOKEN_EWMA_ALPHA,
) -> int:
    """同角色历史实际用量的指数加权移动平均；无样本时返回 0。

    最近一次结果权重最高。调度器只需一个保守的派发前估算，真实用量
    在 worker 返回后由 `TokenBudget.settle` 结算。
    """
    # 只采信成功/部分成功的结果：失败或早停的 worker 往往只用了很少 token，
    # 把它们算进来会系统性低估预留，导致预算超卖。同一任务重试时只取最新
    # 一次尝试，但保留它在原序列中的位置，让 EWMA 的“越新权重越高”仍然成立。
    chosen: dict[str, tuple[int, int, int]] = {}
    for index, result in enumerate(results):
        if str(result.get("role", "")) != role:
            continue
        if str(result.get("status", "")) not in {"success", "partial"}:
            continue
        usage = usage_tokens(result)
        if usage <= 0:
            continue
        task_id = str(result.get("task_id") or f"__idx{index}")
        try:
            attempt = int(result.get("attempt", 1) or 1)
        except (TypeError, ValueError):
            attempt = 1
        previous = chosen.get(task_id)
        if previous is None or attempt >= previous[0]:
            chosen[task_id] = (attempt, index, usage)
    samples = [
        usage for _attempt, _index, usage in sorted(
            chosen.values(), key=lambda item: item[1]
        )
    ]
    if not samples:
        return 0
    value = float(samples[0])
    for sample in samples[1:]:
        value = alpha * sample + (1.0 - alpha) * value
    return int(value)


class RateLimitState:
    """并发上限的自适应升降与退避截止时间。

    - 429：降一个并发槽，按指数退避设置 `not_before`，并告诉调用方 delay
      以便同步进程级冷却；
    - 连续成功：每次恢复一个槽，直到 `max_limit`。
    """

    def __init__(self, *, max_limit: int, backoff_base: float) -> None:
        """初始化并发上限、退避基数与冷却状态。"""
        self.max_limit = max(1, int(max_limit))
        self.current_limit = self.max_limit
        self.backoff_base = max(float(backoff_base), 0.01)
        self.streak = 0
        self.not_before = 0.0

    def on_result(
        self, record: dict[str, Any], *, now: float | None = None
    ) -> float | None:
        """记录一次 worker 结果；被限流时返回需要冷却的秒数。"""
        now = time.monotonic() if now is None else now
        if is_rate_limited(record):
            self.streak += 1
            self.current_limit = max(1, self.current_limit - 1)
            delay = min(
                self.backoff_base * (2 ** (self.streak - 1)), 30.0
            )
            self.not_before = now + delay
            return delay
        self.streak = 0
        if (
            record.get("status") in {"success", "partial"}
            and self.current_limit < self.max_limit
        ):
            self.current_limit += 1
        return None

    def note_global_wait(self, seconds: float, *, now: float | None = None) -> None:
        """进程级冷却也会阻塞派发；取两者的较晚值。"""
        if seconds <= 0:
            return
        now = time.monotonic() if now is None else now
        self.not_before = max(self.not_before, now + seconds)

    def can_launch(self, now: float | None = None) -> bool:
        """当前是否已过冷却截止时间。"""
        now = time.monotonic() if now is None else now
        return now >= self.not_before

    def wait_remaining(self, now: float | None = None) -> float:
        """返回距离可再次派发还需等待的秒数。"""
        now = time.monotonic() if now is None else now
        return max(0.0, self.not_before - now)

    def snapshot(self) -> dict[str, float]:
        """可写入 checkpoint 的状态。

        `not_before` 内部用 monotonic；跨 scheduler 节点调用（甚至跨进程
        resume）必须换成墙钟，否则新进程里的 monotonic 基准没有意义。
        """
        remaining = max(0.0, self.not_before - time.monotonic())
        return {
            "current_limit": float(self.current_limit),
            "streak": float(self.streak),
            "not_before_wall": time.time() + remaining,
        }

    def restore(self, data: Mapping[str, Any] | None) -> None:
        """从 checkpoint 数据恢复并发上限、连续计数与冷却截止。"""
        if not isinstance(data, Mapping):
            return
        try:
            limit = int(data.get("current_limit", self.max_limit))
        except (TypeError, ValueError):
            limit = self.max_limit
        self.current_limit = max(1, min(self.max_limit, limit))
        try:
            self.streak = max(0, int(data.get("streak", 0)))
        except (TypeError, ValueError):
            self.streak = 0
        try:
            wall = float(data.get("not_before_wall", 0.0))
        except (TypeError, ValueError):
            wall = 0.0
        self.not_before = time.monotonic() + max(0.0, wall - time.time())


class TokenBudget:
    """任务级 token 预算：派发前预留、完成后按实际用量结算。

    `limit <= 0` 表示不限制；此时 `can_reserve` 恒为真，`spent` 只做统计。
    """

    def __init__(
        self, limit: int, results: Iterable[dict[str, Any]] = ()
    ) -> None:
        """保存预算上限并按已有结果汇总已用 token。"""
        self.limit = max(0, int(limit or 0))
        self.spent = sum(usage_tokens(result) for result in results)
        self.reserved = 0
        self._reserved_by_task: dict[str, int] = {}

    @property
    def enabled(self) -> bool:
        """`limit>0` 才真正限额；否则视为不限制、只做统计。"""
        return self.limit > 0

    def can_reserve(self, amount: int) -> bool:
        """已用 + 已预留 + 本笔预留是否仍在上限内；不限额时恒为真。"""
        if not self.enabled:
            return True
        return self.spent + self.reserved + max(0, int(amount)) <= self.limit

    def reserve(self, task_id: str, amount: int) -> bool:
        """为任务预留 token；超额返回 False 且不改变状态。"""
        amount = max(0, int(amount))
        if not self.can_reserve(amount):
            return False
        self.reserved += amount
        self._reserved_by_task[task_id] = amount
        return True

    def release(self, task_id: str) -> int:
        """释放某任务的全部预留，返回释放量（未预约为 0）。"""
        amount = self._reserved_by_task.pop(task_id, 0)
        self.reserved = max(0, self.reserved - amount)
        return amount

    def settle(self, task_id: str, record: dict[str, Any]) -> None:
        """worker 返回：释放预留并累计真实用量。"""
        self.release(task_id)
        self.spent += usage_tokens(record)
