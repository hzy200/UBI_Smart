"""跨进程限流协调。

provider router 在收到 429 时把对应 provider 置入冷却；scheduler 在 worker
报告限流时把“全局”置入短暂冷却。状态可以落到宿主侧 JSON 文件，多个
`agent` 进程共享同一份冷却，避免 A 进程刚被 429 打回、B 进程立刻又去撞。

文件访问使用平台文件锁 + 原子替换；读写失败时退化为进程内状态。
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ubismart.platform.filelock import FileLock, NullLock

DEFAULT_COOLDOWN_S = 2.0
MAX_COOLDOWN_S = 60.0
# run 用量是诊断数据，不是长期账本：只保留最近这么多个 run，避免
# 长期使用后 `.agent/rate_limits.json` 无限增长。
MAX_RUNS = 200


@dataclass
class ProviderState:
    """单个 provider 的共享状态：冷却、失败计数、累计用量与自适应并发。

    同一份状态会被多个进程经 JSON 文件合并，因此字段都用“取 max/整体替换”
    等幂等方式收敛；`concurrency=0` 表示尚无进程写过共享并发上限。
    """

    blocked_until: float = 0.0
    consecutive: int = 0
    last_error: str = ""
    successes: int = 0
    updated_at: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    # provider 的 prefix cache：命中/未命中 token（provider 不回报时为 0）
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    # 跨进程共享的 LLM 自适应并发上限；0 = 未设置（各进程用自己的默认）。
    concurrency: int = 0


@dataclass
class RateLimitCoordinator:
    """跨进程限流/用量协调器（进程内单例，进程间靠共享 JSON 文件）。

    负责：provider 429 指数退避冷却、全局短路冷却、run/session/provider 三级
    用量累加、AIMD 并发上限的跨进程收敛。所有共享文件读写都用文件锁 + 原子替换；
    读失败按“无共享状态”处理、写失败静默吞掉，保证限流协调永不阻塞主流程。
    """

    base_cooldown: float = DEFAULT_COOLDOWN_S
    max_cooldown: float = MAX_COOLDOWN_S
    path: Path | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _providers: dict[str, ProviderState] = field(default_factory=dict)
    _global_until: float = 0.0
    _runs: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 会话级累计用量：同一 thread 的多轮 run 累加，**不随 start_run(reset=True)
    # 归零**。run 预算管“这一轮”，session 预算管“这个会话总共”。
    _sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    _cache_mtime: float = -1.0
    _cache_size: int = -1

    # ---------------- 配置 / 共享状态 ----------------

    def configure(self, path: str | Path | None) -> None:
        """设置共享状态文件路径；`None`/空串/`:memory:` 表示只用进程内状态。

        路径变化时清空文件缓存并立即同步一次，切换工作区后不会沿用旧冷却。
        """
        with self._lock:
            new_path: Path | None
            if path is None:
                new_path = None
            elif isinstance(path, str) and path in ("", ":memory:"):
                new_path = None
            else:
                new_path = Path(path)
            if new_path == self.path:
                return
            self.path = new_path
            self._cache_mtime = -1.0
            self._cache_size = -1
            self._sync_from_shared_locked()

    @property
    def lock_path(self) -> Path | None:
        """共享文件对应的锁文件路径（在原文件后缀后再加 `.lock`）。"""
        return self.path.with_suffix(self.path.suffix + ".lock") if self.path else None

    def _read_shared_locked(self) -> dict[str, Any] | None:
        """读取共享文件；mtime/size 未变则返回 `None` 复用本地缓存。

        文件缺失、解析失败、非 dict 都返回 `None`，由调用方决定是否清空状态。
        """
        if self.path is None:
            return None
        try:
            stat = self.path.stat()
        except OSError:
            return None
        if stat.st_mtime == self._cache_mtime and stat.st_size == self._cache_size:
            return None
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        self._cache_mtime = stat.st_mtime
        self._cache_size = stat.st_size
        return payload if isinstance(payload, dict) else None

    def _clear_shared_state_locked(self) -> None:
        """共享文件不存在时清空本地镜像，防止沿用已被 reset 的旧冷却。"""
        # 共享文件被删除（例如另一个进程 reset）：同步清空本地状态。
        self._providers.clear()
        self._global_until = 0.0
        self._cache_mtime = -1.0
        self._cache_size = -1

    def _merge_global_locked(self, payload: dict[str, Any]) -> None:
        """合并全局冷却，取较晚的截止时间；非法值忽略。"""
        try:
            self._global_until = max(
                self._global_until, float(payload.get("global_until", 0.0))
            )
        except (TypeError, ValueError):
            pass

    @staticmethod
    def _provider_times(raw: dict[str, Any]) -> tuple[float, float]:
        """取出 provider 的 `(blocked_until, updated_at)`，非法值归零。"""
        try:
            return (
                float(raw.get("blocked_until", 0.0)),
                float(raw.get("updated_at", 0.0)),
            )
        except (TypeError, ValueError):
            return 0.0, 0.0

    @staticmethod
    def _replace_provider_state(
        state: ProviderState,
        raw: dict[str, Any],
        blocked_until: float,
        updated_at: float,
    ) -> None:
        """共享文件里的状态更新时整体替换本地副本（而非逐字段取 max）。"""
        # 共享文件里是更新的状态：整体替换，success 才能清掉本地冷却。
        state.blocked_until = blocked_until
        state.consecutive = int(raw.get("consecutive", 0) or 0)
        state.last_error = str(raw.get("last_error", ""))[:200]
        state.successes = int(raw.get("successes", 0) or 0)
        state.input_tokens = int(raw.get("input_tokens", 0) or 0)
        state.output_tokens = int(raw.get("output_tokens", 0) or 0)
        state.cost_usd = float(raw.get("cost_usd", 0.0) or 0.0)
        state.cache_hit_tokens = int(raw.get("cache_hit_tokens", 0) or 0)
        state.cache_miss_tokens = int(raw.get("cache_miss_tokens", 0) or 0)
        state.concurrency = max(0, int(raw.get("concurrency", 0) or 0))
        state.updated_at = updated_at

    @staticmethod
    def _merge_provider_state(
        state: ProviderState,
        raw: dict[str, Any],
        blocked_until: float,
    ) -> None:
        """本地更新时不覆盖共享文件里的更新状态：逐字段取较保守/较大值。"""
        if blocked_until >= state.blocked_until:
            state.blocked_until = blocked_until
            state.last_error = str(raw.get("last_error", ""))[:200]
        state.consecutive = max(
            state.consecutive, int(raw.get("consecutive", 0) or 0)
        )
        state.successes = max(
            state.successes, int(raw.get("successes", 0) or 0)
        )
        state.input_tokens = max(
            state.input_tokens, int(raw.get("input_tokens", 0) or 0)
        )
        state.output_tokens = max(
            state.output_tokens, int(raw.get("output_tokens", 0) or 0)
        )
        state.cost_usd = max(
            state.cost_usd, float(raw.get("cost_usd", 0.0) or 0.0)
        )
        state.cache_hit_tokens = max(
            state.cache_hit_tokens,
            int(raw.get("cache_hit_tokens", 0) or 0),
        )
        state.cache_miss_tokens = max(
            state.cache_miss_tokens,
            int(raw.get("cache_miss_tokens", 0) or 0),
        )

    def _merge_providers_locked(self, providers: dict[str, Any]) -> None:
        """按 `updated_at` 判断该整体替换还是逐字段合并单个 provider。"""
        for key, raw in providers.items():
            if not isinstance(raw, dict):
                continue
            blocked_until, updated_at = self._provider_times(raw)
            state = self._providers.setdefault(str(key), ProviderState())
            if updated_at > state.updated_at:
                self._replace_provider_state(
                    state, raw, blocked_until, updated_at
                )
            else:
                self._merge_provider_state(state, raw, blocked_until)

    @staticmethod
    def _merge_run_usage(
        current: dict[str, Any], raw_run: dict[str, Any]
    ) -> None:
        """run 级用量逐字段取 max，避免并发写入互相覆盖。"""
        for field_name in (
            "input_tokens",
            "output_tokens",
            "cache_hit_tokens",
            "cache_miss_tokens",
        ):
            current[field_name] = max(
                int(current.get(field_name, 0) or 0),
                int(raw_run.get(field_name, 0) or 0),
            )
        current["cost_usd"] = max(
            float(current.get("cost_usd", 0.0) or 0.0),
            float(raw_run.get("cost_usd", 0.0) or 0.0),
        )

    def _merge_run_providers(
        self, current: dict[str, Any], raw_providers: dict[str, Any]
    ) -> None:
        """合并 run 内按 provider 拆分的用量，逐字段取 max。"""
        providers = current.setdefault("providers", {})
        for provider_key, raw_usage in raw_providers.items():
            if not isinstance(raw_usage, dict):
                continue
            provider_usage = providers.setdefault(
                str(provider_key),
                {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
            )
            for field_name in (
                "input_tokens",
                "output_tokens",
                "cache_hit_tokens",
                "cache_miss_tokens",
            ):
                provider_usage[field_name] = max(
                    int(provider_usage.get(field_name, 0) or 0),
                    int(raw_usage.get(field_name, 0) or 0),
                )
            provider_usage["cost_usd"] = max(
                float(provider_usage.get("cost_usd", 0.0) or 0.0),
                float(raw_usage.get("cost_usd", 0.0) or 0.0),
            )

    def _merge_run_locked(
        self, key: str, raw_run: dict[str, Any]
    ) -> None:
        """按 `started_at` 区分“同一代”与“新一代”run。

        共享文件更新（别的进程刚 `start_run(reset=True)`）时整体替换，否则会
        被旧计数立刻抵消；本地已进入更新一代时忽略旧快照，避免计数被抬回。
        """
        raw_started = float(raw_run.get("started_at", 0.0) or 0.0)
        current = self._runs.setdefault(key, self._empty_run())
        current_started = float(current.get("started_at", 0.0) or 0.0)

        if raw_started > current_started + 1e-6:
            # 共享文件里是更新的一代（例如别的进程刚 start_run(reset=True)）：
            # 整体替换，不能和旧计数取 max，否则 reset 会被立刻抵消。
            current.clear()
            current.update(self._empty_run(started_at=raw_started))
            current_started = raw_started
        elif raw_started + 1e-6 < current_started:
            # 本地已经进入更新的一代，旧快照不应把计数抬回去。
            return

        self._merge_run_usage(current, raw_run)
        if raw_started and not current_started:
            current["started_at"] = raw_started
        raw_providers = raw_run.get("providers")
        if not isinstance(raw_providers, dict):
            return
        self._merge_run_providers(current, raw_providers)

    def _merge_runs_locked(self, runs: dict[str, Any]) -> None:
        """逐个 run 合并，非 dict 条目跳过。"""
        for run_id, raw_run in runs.items():
            if not isinstance(raw_run, dict):
                continue
            self._merge_run_locked(str(run_id), raw_run)

    @staticmethod
    def _merge_session_usage(
        current: dict[str, Any], raw_session: dict[str, Any]
    ) -> None:
        """把共享文件里的单个会话用量合并进本地副本（含 `updated_at`）。"""
        # 会话用量只增不减：取 max 合并，避免跨进程写入互相覆盖。
        for field_name in (
            "input_tokens",
            "output_tokens",
            "cache_hit_tokens",
            "cache_miss_tokens",
        ):
            current[field_name] = max(
                int(current.get(field_name, 0) or 0),
                int(raw_session.get(field_name, 0) or 0),
            )
        current["cost_usd"] = max(
            float(current.get("cost_usd", 0.0) or 0.0),
            float(raw_session.get("cost_usd", 0.0) or 0.0),
        )
        current["updated_at"] = max(
            float(current.get("updated_at", 0.0) or 0.0),
            float(raw_session.get("updated_at", 0.0) or 0.0),
        )

    def _merge_sessions_locked(self, sessions: dict[str, Any]) -> None:
        """逐个会话合并累计用量，非 dict 条目跳过。"""
        for session_id, raw_session in sessions.items():
            if not isinstance(raw_session, dict):
                continue
            current = self._sessions.setdefault(
                str(session_id), self._empty_session()
            )
            self._merge_session_usage(current, raw_session)

    def _sync_from_shared_locked(self) -> None:
        """把共享文件里的最新状态合并进本地镜像。

        文件被删除时清空本地状态；读不到或为空时保持现状（退化到进程内）。
        """
        if self.path is not None:
            try:
                self.path.stat()
            except OSError:
                self._clear_shared_state_locked()
                return
        payload = self._read_shared_locked()
        if not payload:
            return
        self._merge_global_locked(payload)
        providers = payload.get("providers")
        if isinstance(providers, dict):
            self._merge_providers_locked(providers)
        runs = payload.get("runs")
        if isinstance(runs, dict):
            self._merge_runs_locked(runs)
        sessions = payload.get("sessions")
        if isinstance(sessions, dict):
            self._merge_sessions_locked(sessions)

    @staticmethod
    def _empty_run(*, started_at: float = 0.0) -> dict[str, Any]:
        """新建一个零值的 run 用量记录。"""
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "cache_hit_tokens": 0,
            "cache_miss_tokens": 0,
            "started_at": started_at,
            "providers": {},
        }

    @staticmethod
    def _empty_session() -> dict[str, Any]:
        """新建一个零值的会话用量记录。"""
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "cache_hit_tokens": 0,
            "cache_miss_tokens": 0,
            "updated_at": 0.0,
        }

    def _prune_runs_locked(self) -> None:
        """按时间保留最近 MAX_RUNS 个 run/session，避免共享文件无限增长。"""
        if len(self._runs) > MAX_RUNS:
            ordered = sorted(
                self._runs.items(),
                key=lambda item: float(
                    item[1].get("started_at", 0.0) or 0.0
                ),
            )
            for run_id, _ in ordered[: max(0, len(self._runs) - MAX_RUNS)]:
                self._runs.pop(run_id, None)
        if len(self._sessions) > MAX_RUNS:
            ordered = sorted(
                self._sessions.items(),
                key=lambda item: float(
                    item[1].get("updated_at", 0.0) or 0.0
                ),
            )
            for session_id, _ in ordered[
                : max(0, len(self._sessions) - MAX_RUNS)
            ]:
                self._sessions.pop(session_id, None)

    def _write_shared_locked(self, *, acquire_lock: bool = True) -> None:
        """把当前状态原子写回共享文件（先写临时文件再 `os.replace`）。

        写盘失败静默忽略：限流协调是尽力而为，不能让磁盘问题阻塞调用。
        `acquire_lock=False` 供已持锁的调用方复用，避免同一线程重复加锁。
        """
        if self.path is None:
            return
        self._prune_runs_locked()
        payload = {
            "global_until": self._global_until,
            "runs": self._runs,
            "sessions": self._sessions,
            "providers": {
                key: {
                    "blocked_until": state.blocked_until,
                    "consecutive": state.consecutive,
                    "last_error": state.last_error,
                    "successes": state.successes,
                    "updated_at": state.updated_at,
                    "input_tokens": state.input_tokens,
                    "output_tokens": state.output_tokens,
                    "cost_usd": state.cost_usd,
                    "cache_hit_tokens": state.cache_hit_tokens,
                    "cache_miss_tokens": state.cache_miss_tokens,
                    "concurrency": state.concurrency,
                }
                for key, state in self._providers.items()
            },
        }
        lock_path = self.lock_path
        context = (
            FileLock(lock_path)
            if acquire_lock and lock_path is not None
            else NullLock()
        )
        with context:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temp = self.path.with_suffix(self.path.suffix + ".tmp")
                temp.write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )
                os.replace(temp, self.path)
                stat = self.path.stat()
                self._cache_mtime = stat.st_mtime
                self._cache_size = stat.st_size
            except OSError:
                pass

    # ---------------- 查询 ----------------

    def remaining(self, key: str) -> float:
        """该 provider 距冷却结束还剩多少秒；0 表示可用。"""
        now = time.time()
        with self._lock:
            self._sync_from_shared_locked()
            state = self._providers.get(key)
            return max(0.0, (state.blocked_until if state else 0.0) - now)

    def global_remaining(self) -> float:
        """全局短路冷却剩余秒数；0 表示未全局封锁。"""
        now = time.time()
        with self._lock:
            self._sync_from_shared_locked()
            return max(0.0, self._global_until - now)

    # ---------------- 变更 ----------------

    def concurrency_limit(self, key: str) -> int:
        """跨进程共享的并发上限；0 表示没有其他进程写过。"""
        with self._lock:
            self._sync_from_shared_locked()
            state = self._providers.get(key)
            return max(0, int(state.concurrency)) if state is not None else 0

    def record_concurrency(self, key: str, value: int) -> int:
        """写入共享并发上限（AIMD 的收敛结果），返回最终值。"""
        with self._lock:
            lock_path = self.lock_path
            context = (
                FileLock(lock_path) if lock_path is not None else NullLock()
            )
            with context:
                if self.path is not None:
                    self._cache_mtime = -1.0
                    self._cache_size = -1
                self._sync_from_shared_locked()
                state = self._providers.setdefault(key, ProviderState())
                state.concurrency = max(0, int(value))
                state.updated_at = max(time.time(), state.updated_at + 1e-6)
                self._write_shared_locked(acquire_lock=False)
                return state.concurrency

    def usage(self, key: str) -> dict[str, float]:
        """返回该 provider 的累计用量（含 prefix cache 命中/未命中）。"""
        with self._lock:
            self._sync_from_shared_locked()
            state = self._providers.get(key)
            if state is None:
                return {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
            return {
                "input_tokens": state.input_tokens,
                "output_tokens": state.output_tokens,
                "cost_usd": state.cost_usd,
                "cache_hit_tokens": state.cache_hit_tokens,
                "cache_miss_tokens": state.cache_miss_tokens,
            }

    def start_run(self, run_id: str, *, reset: bool = False) -> None:
        """登记一次运行。

        `reset=True` 用于**全新一轮 run**：`run_id`（runtime 用 thread_id）会在
        同一会话里被复用，若只 setdefault，第二轮的成本与预算会继承第一轮。
        resume 必须传 `reset=False`，否则挂起前的用量会被清零。
        """
        with self._lock:
            self._sync_from_shared_locked()
            now = time.time()
            if reset:
                self._runs[run_id] = self._empty_run(started_at=now)
            else:
                run = self._runs.setdefault(run_id, self._empty_run())
                run.setdefault("started_at", now)
            self._write_shared_locked()

    def run_usage(self, run_id: str) -> dict[str, Any]:
        """返回单次 run 的用量与按 provider 的拆分（不含 sessions 累计）。"""
        with self._lock:
            self._sync_from_shared_locked()
            raw = self._runs.get(run_id) or {}
            return {
                "input_tokens": int(raw.get("input_tokens", 0) or 0),
                "output_tokens": int(raw.get("output_tokens", 0) or 0),
                "cost_usd": float(raw.get("cost_usd", 0.0) or 0.0),
                "cache_hit_tokens": int(
                    raw.get("cache_hit_tokens", 0) or 0
                ),
                "cache_miss_tokens": int(
                    raw.get("cache_miss_tokens", 0) or 0
                ),
                "started_at": float(raw.get("started_at", 0.0) or 0.0),
                "providers": {
                    str(key): dict(value)
                    for key, value in (raw.get("providers") or {}).items()
                    if isinstance(value, dict)
                },
            }

    def session_usage(self, session_id: str) -> dict[str, Any]:
        """同一 thread 的跨 run 累计用量（不受 `start_run(reset=True)` 影响）。"""
        with self._lock:
            self._sync_from_shared_locked()
            raw = self._sessions.get(session_id) or {}
            return {
                "input_tokens": int(raw.get("input_tokens", 0) or 0),
                "output_tokens": int(raw.get("output_tokens", 0) or 0),
                "cost_usd": float(raw.get("cost_usd", 0.0) or 0.0),
                "cache_hit_tokens": int(
                    raw.get("cache_hit_tokens", 0) or 0
                ),
                "cache_miss_tokens": int(
                    raw.get("cache_miss_tokens", 0) or 0
                ),
                "updated_at": float(raw.get("updated_at", 0.0) or 0.0),
            }

    def record_usage(
        self,
        key: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        run_id: str = "",
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int = 0,
    ) -> None:
        """原子累加 provider / run 用量；多进程下不会丢增量。"""
        with self._lock:
            lock_path = self.lock_path
            context = (
                FileLock(lock_path)
                if lock_path is not None
                else NullLock()
            )
            with context:
                if self.path is not None:
                    # 强制重读，拿到锁之前其他进程可能已经累加过。
                    self._cache_mtime = -1.0
                    self._cache_size = -1
                self._sync_from_shared_locked()
                state = self._providers.setdefault(key, ProviderState())
                add_in = max(0, int(input_tokens))
                add_out = max(0, int(output_tokens))
                add_cost = max(0.0, float(cost_usd))
                add_hit = max(0, int(cache_hit_tokens))
                add_miss = max(0, int(cache_miss_tokens))
                state.input_tokens += add_in
                state.output_tokens += add_out
                state.cost_usd += add_cost
                state.cache_hit_tokens += add_hit
                state.cache_miss_tokens += add_miss
                state.updated_at = max(time.time(), state.updated_at + 1e-6)
                if run_id:
                    run = self._runs.setdefault(
                        run_id,
                        {
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cost_usd": 0.0,
                            "cache_hit_tokens": 0,
                            "cache_miss_tokens": 0,
                            "providers": {},
                        },
                    )
                    run.setdefault("started_at", time.time())
                    run["input_tokens"] = int(run.get("input_tokens", 0)) + add_in
                    run["output_tokens"] = (
                        int(run.get("output_tokens", 0)) + add_out
                    )
                    run["cost_usd"] = float(run.get("cost_usd", 0.0)) + add_cost
                    run["cache_hit_tokens"] = (
                        int(run.get("cache_hit_tokens", 0)) + add_hit
                    )
                    run["cache_miss_tokens"] = (
                        int(run.get("cache_miss_tokens", 0)) + add_miss
                    )
                    provider_usage = run.setdefault("providers", {}).setdefault(
                        key,
                        {
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cost_usd": 0.0,
                            "cache_hit_tokens": 0,
                            "cache_miss_tokens": 0,
                        },
                    )
                    provider_usage["input_tokens"] = (
                        int(provider_usage.get("input_tokens", 0)) + add_in
                    )
                    provider_usage["output_tokens"] = (
                        int(provider_usage.get("output_tokens", 0)) + add_out
                    )
                    provider_usage["cost_usd"] = (
                        float(provider_usage.get("cost_usd", 0.0)) + add_cost
                    )
                    provider_usage["cache_hit_tokens"] = (
                        int(provider_usage.get("cache_hit_tokens", 0)) + add_hit
                    )
                    provider_usage["cache_miss_tokens"] = (
                        int(provider_usage.get("cache_miss_tokens", 0)) + add_miss
                    )
                    # run_id 同时充当会话键（runtime 用 thread_id）。
                    # reset=True 只归零 `_runs`，不会动这里。
                    session = self._sessions.setdefault(
                        run_id, self._empty_session()
                    )
                    session["input_tokens"] = (
                        int(session.get("input_tokens", 0)) + add_in
                    )
                    session["output_tokens"] = (
                        int(session.get("output_tokens", 0)) + add_out
                    )
                    session["cost_usd"] = (
                        float(session.get("cost_usd", 0.0)) + add_cost
                    )
                    session["cache_hit_tokens"] = (
                        int(session.get("cache_hit_tokens", 0)) + add_hit
                    )
                    session["cache_miss_tokens"] = (
                        int(session.get("cache_miss_tokens", 0)) + add_miss
                    )
                    session["updated_at"] = max(
                        time.time(),
                        float(session.get("updated_at", 0.0) or 0.0),
                    )
                self._write_shared_locked(acquire_lock=False)

    def record_success(self, key: str) -> None:
        """记录一次成功：清除冷却与连续失败计数，successes 自增。"""
        with self._lock:
            self._sync_from_shared_locked()
            state = self._providers.setdefault(key, ProviderState())
            state.blocked_until = 0.0
            state.consecutive = 0
            state.last_error = ""
            state.successes += 1
            state.updated_at = max(time.time(), state.updated_at + 1e-6)
            self._write_shared_locked()

    def record_rate_limit(
        self, key: str, *, retry_after: float | None = None
    ) -> float:
        """记录一次 429：按连续次数指数退避，`retry_after` 优先，返回冷却秒数。

        延迟夹在 `[0.01, max_cooldown]`，既不会立刻重试，也不会无限拉长。
        """
        with self._lock:
            self._sync_from_shared_locked()
            state = self._providers.setdefault(key, ProviderState())
            state.consecutive += 1
            delay = retry_after
            if delay is None:
                delay = self.base_cooldown * (2 ** (state.consecutive - 1))
            delay = max(0.01, min(float(delay), self.max_cooldown))
            state.blocked_until = time.time() + delay
            state.last_error = "rate limited"
            state.updated_at = max(time.time(), state.updated_at + 1e-6)
            self._write_shared_locked()
            return delay

    def record_error(self, key: str, message: str = "") -> None:
        """记录非 429 错误消息（截断到 200 字符），不进入冷却。"""
        with self._lock:
            self._sync_from_shared_locked()
            state = self._providers.setdefault(key, ProviderState())
            state.last_error = message[:200]
            state.updated_at = max(time.time(), state.updated_at + 1e-6)
            self._write_shared_locked()

    def block_all(self, seconds: float) -> None:
        """把全局置入短暂冷却（取较晚截止），用于 scheduler 观察到的全局限流。"""
        delay = max(0.01, min(float(seconds), self.max_cooldown))
        with self._lock:
            self._sync_from_shared_locked()
            self._global_until = max(
                self._global_until, time.time() + delay
            )
            self._write_shared_locked()

    def reset(self) -> None:
        """清空本地状态并删除共享文件（供 `agent` 重置/测试使用）。"""
        with self._lock:
            self._providers.clear()
            self._runs.clear()
            self._sessions.clear()
            self._global_until = 0.0
            self._cache_mtime = -1.0
            self._cache_size = -1
            if self.path is not None:
                try:
                    self.path.unlink()
                except OSError:
                    pass


# 进程内共享的默认协调器；router 与 deepseek.build_llm 都复用它并配置共享路径。
GLOBAL_LIMITER = RateLimitCoordinator()
