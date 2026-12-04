"""多 provider 路由、fallback 与全局限流协调。

验证限流冷却、错误回退、成本/优先级策略、配额与能力过滤、usage 记账，
以及并发治理（AIMD）等构建与调度行为；`build_llm` 的配置解析也在此覆盖。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from langchain_openai import ChatOpenAI

from ubismart.config import Settings
from ubismart.llm.deepseek import (
    MissingApiKeyError,
    ProviderConfigError,
    build_llm,
)
from ubismart.llm.ratelimit import RateLimitCoordinator
from ubismart.llm.router import ProviderRouter, ProviderUnavailableError


class _RateLimit(Exception):
    """模拟 HTTP 429 的异常。"""
    status_code = 429


class _Response:
    """带 usage_metadata 的最小模型响应。"""
    def __init__(self, content: str, usage: tuple[int, int]) -> None:
        """保存内容并按输入/输出 token 组装 usage。"""
        self.content = content
        self.usage_metadata = {
            "input_tokens": usage[0],
            "output_tokens": usage[1],
        }


class _Provider:
    """可配置错误、文本与用量的假 provider。"""
    def __init__(
        self,
        name: str,
        *,
        error: Exception | None = None,
        text: str = "ok",
        usage: tuple[int, int] | None = None,
    ) -> None:
        """保存 provider 配置并初始化工具列表。"""
        self.name = name
        self.error = error
        self.text = text
        self.usage = usage
        self.tools: list[str] = []
        self.model_name = f"{name}-model"

    async def ainvoke(self, messages, config=None, **kwargs):
        """有错误时抛出，否则返回响应或文本。"""
        if self.error is not None:
            raise self.error
        return _Response(self.text, self.usage) if self.usage else self.text

    async def astream(self, messages, config=None, **kwargs):
        """有错误时抛出，否则产出单段文本。"""
        if self.error is not None:
            raise self.error
        yield self.text

    def bind_tools(self, tools, **kwargs):
        """记录绑定工具并返回自身。"""
        self.tools = [str(tool) for tool in tools]
        return self

    def with_structured_output(self, schema, **kwargs):
        """返回自身以支持链式调用。"""
        return self

    def with_retry(self, **kwargs):
        """返回自身以支持链式调用。"""
        return self


def _router(
    *providers: _Provider,
    max_cooldown: float = 0.05,
    base_cooldown: float = 0.01,
) -> tuple[ProviderRouter, RateLimitCoordinator]:
    """用给定 provider 构造路由与限流协调器。"""
    limiter = RateLimitCoordinator(
        base_cooldown=base_cooldown, max_cooldown=max_cooldown
    )
    router = ProviderRouter(
        list(providers),
        [provider.name for provider in providers],
        [f"key-{provider.name}" for provider in providers],
        limiter=limiter,
        max_wait_s=0.1,
    )
    return router, limiter


def test_rate_limited_provider_falls_back_to_the_next() -> None:
    """主 provider 429 后回退到备用，主键进入冷却、备键不受影响。"""
    # 冷却窗口要明显长于 runner 的调度开销；默认 0.05s 可能在断言前过期。
    router, limiter = _router(
        _Provider("primary", error=_RateLimit("429")),
        _Provider("backup", text="from backup"),
        base_cooldown=60,
        max_cooldown=60,
    )

    result = asyncio.run(router.ainvoke([]))

    assert result == "from backup"
    assert limiter.remaining("key-primary") > 0
    assert limiter.remaining("key-backup") == 0


def test_generic_error_falls_back_when_enabled() -> None:
    """默认开启时，非 429 的普通错误也会回退到下一个 provider。"""
    router, _ = _router(
        _Provider("primary", error=RuntimeError("boom")),
        _Provider("backup", text="ok"),
    )

    assert asyncio.run(router.ainvoke([])) == "ok"


def test_fallback_can_be_disabled() -> None:
    """关闭 fallback 后，错误原样抛出，不静默换 provider。"""
    limiter = RateLimitCoordinator()
    router = ProviderRouter(
        [
            _Provider("primary", error=RuntimeError("boom")),
            _Provider("backup", text="ok"),
        ],
        ["primary", "backup"],
        ["k1", "k2"],
        limiter=limiter,
        fallback_on_error=False,
    )

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(router.ainvoke([]))


def test_all_blocked_waits_for_the_shortest_cooldown() -> None:
    """全部键都在冷却时，等最短冷却结束后用最先恢复的 provider。"""
    router, limiter = _router(
        _Provider("primary", text="recovered"),
        _Provider("backup", text="backup"),
    )
    limiter.record_rate_limit("key-primary", retry_after=0.01)
    limiter.record_rate_limit("key-backup", retry_after=0.01)

    assert asyncio.run(router.ainvoke([])) == "recovered"


def test_stream_falls_back_before_first_chunk() -> None:
    """流式输出在首个 chunk 之前失败时，可以在备用 provider 上重新开始。"""
    router, _ = _router(
        _Provider("primary", error=_RateLimit("429")),
        _Provider("backup", text="streamed"),
    )

    async def collect() -> list[str]:
        """收集备用 provider 的完整流式输出。"""
        return [chunk async for chunk in router.astream([])]

    assert asyncio.run(collect()) == ["streamed"]


def test_cost_strategy_prefers_the_cheaper_provider() -> None:
    """cost 策略按单价选更便宜的 provider。"""
    limiter = RateLimitCoordinator()
    router = ProviderRouter(
        [_Provider("expensive", text="expensive"), _Provider("cheap", text="cheap")],
        ["expensive", "cheap"],
        ["k-expensive", "k-cheap"],
        limiter=limiter,
        costs=[(100.0, 100.0), (1.0, 1.0)],
        strategy="cost",
    )

    assert asyncio.run(router.ainvoke([])) == "cheap"


def test_priority_strategy_keeps_config_order() -> None:
    """priority 策略按配置顺序选，不受单价影响。"""
    limiter = RateLimitCoordinator()
    router = ProviderRouter(
        [_Provider("first", text="first"), _Provider("cheap", text="cheap")],
        ["first", "cheap"],
        ["k-first", "k-cheap"],
        limiter=limiter,
        costs=[(100.0, 100.0), (1.0, 1.0)],
        strategy="priority",
    )

    assert asyncio.run(router.ainvoke([])) == "first"


def test_provider_quota_is_enforced_after_usage() -> None:
    """provider 的 token 配额用满后，下一次调用自动换到备用。"""
    limiter = RateLimitCoordinator()
    router = ProviderRouter(
        [
            _Provider("limited", text="limited", usage=(80, 20)),
            _Provider("backup", text="backup", usage=(10, 0)),
        ],
        ["limited", "backup"],
        ["k-limited", "k-backup"],
        limiter=limiter,
        quotas=[{"max_tokens": 100}, {}],
        strategy="priority",
    )

    first = asyncio.run(router.ainvoke([]))
    second = asyncio.run(router.ainvoke([]))

    assert first.content == "limited"
    assert second.content == "backup"
    usage = limiter.usage("k-limited")
    assert usage["input_tokens"] + usage["output_tokens"] == 100


def test_task_type_filters_candidates() -> None:
    """task_type 过滤只留下声明支持该类型的 provider。"""
    limiter = RateLimitCoordinator()
    router = ProviderRouter(
        [_Provider("worker", text="worker"), _Provider("agent", text="agent")],
        ["worker", "agent"],
        ["k-worker", "k-agent"],
        limiter=limiter,
        task_type="worker",
        task_types=[{"worker"}, {"agent"}],
        strategy="priority",
    )

    assert asyncio.run(router.ainvoke([])) == "worker"


def test_required_capabilities_filter_candidates() -> None:
    """required_capabilities 过滤没有所需能力（如 tools）的 provider。"""
    limiter = RateLimitCoordinator()
    router = ProviderRouter(
        [
            _Provider("text-only", text="text"),
            _Provider("tools", text="tools"),
        ],
        ["text-only", "tools"],
        ["k-text", "k-tools"],
        limiter=limiter,
        required_capabilities=("tools",),
        capabilities=[{"chat"}, {"chat", "tools"}],
        strategy="priority",
    )

    assert asyncio.run(router.ainvoke([])) == "tools"


def test_bind_tools_is_applied_to_every_provider() -> None:
    """bind_tools 广播到所有候选 provider，换 provider 后工具仍可用。"""
    primary = _Provider("primary")
    backup = _Provider("backup")
    router, _ = _router(primary, backup)

    router.bind_tools(["file_read", "search_code"])

    assert primary.tools == ["file_read", "search_code"]
    assert backup.tools == ["file_read", "search_code"]


def test_unavailable_error_is_explicit() -> None:
    """所有 provider 都不可用时抛明确的 ProviderUnavailableError。"""
    # 冷却窗口必须明显长于 runner 的启动/调度开销：默认 0.05s 在慢机器上
    # 可能在 ainvoke 之前就过期，provider 变为可用，断言就会随机失败。
    router, limiter = _router(_Provider("primary", text="ok"), max_cooldown=60)
    limiter.record_rate_limit("key-primary", retry_after=60)
    router._max_wait_s = 0  # type: ignore[attr-defined]

    with pytest.raises(ProviderUnavailableError, match="provider"):
        asyncio.run(router.ainvoke([]))


# ---------------- build_llm ----------------

def test_single_provider_keeps_chatopenai() -> None:
    """只配一个 provider 时仍返回裸 ChatOpenAI，不套路由。"""
    settings = Settings(_env_file=None, deepseek_api_key="sk-test")
    assert isinstance(build_llm(settings, streaming=False), ChatOpenAI)


def test_multiple_providers_build_a_router() -> None:
    """多个 provider 构建路由，成本与配额按配置顺序解析。"""
    settings = Settings(
        _env_file=None,
        llm_providers=json.dumps(
            [
                {
                    "name": "primary",
                    "base_url": "https://primary.invalid",
                    "api_key": "k1",
                    "model": "m1",
                    "input_cost_per_1m": 2,
                    "output_cost_per_1m": 3,
                    "max_tokens": 10_000,
                },
                {
                    "name": "backup",
                    "base_url": "https://backup.invalid",
                    "api_key": "k2",
                    "model": "m2",
                    "priority": 1,
                    "input_cost_per_1m": 1,
                    "output_cost_per_1m": 1,
                },
            ]
        ),
    )
    llm = build_llm(settings, streaming=False)
    assert isinstance(llm, ProviderRouter)
    assert llm.provider_names == ("primary", "backup")
    assert llm._costs == [(2.0, 3.0), (1.0, 1.0)]  # type: ignore[attr-defined]
    assert llm._quotas[0]["max_tokens"] == 10_000  # type: ignore[attr-defined]


def test_build_filters_by_task_type_and_capability() -> None:
    """构建时按 task_type 选 provider；无匹配则抛配置错误。"""
    settings = Settings(
        _env_file=None,
        llm_providers=json.dumps(
            [
                {
                    "name": "agent-only",
                    "api_key": "k1",
                    "model": "agent-model",
                    "task_types": ["agent"],
                    "capabilities": ["tools"],
                },
                {
                    "name": "worker-only",
                    "api_key": "k2",
                    "model": "worker-model",
                    "task_types": ["worker"],
                    "capabilities": ["tools"],
                },
            ]
        ),
    )

    worker = build_llm(settings, streaming=False, task_type="worker")
    assert worker.model_name == "worker-model"

    with pytest.raises(ProviderConfigError):
        build_llm(settings, streaming=False, task_type="missing")


def test_invalid_provider_json_is_reported() -> None:
    """provider 配置 JSON 非法时抛 ProviderConfigError，而不是静默降级。"""
    settings = Settings(_env_file=None, llm_providers="{not json")
    with pytest.raises(ProviderConfigError):
        build_llm(settings)


def test_missing_keys_are_reported() -> None:
    """缺少 API Key 时抛 MissingApiKeyError。"""
    settings = Settings(_env_file=None, deepseek_api_key="")
    with pytest.raises(MissingApiKeyError):
        build_llm(settings)


def test_usage_of_extracts_prefix_cache_tokens() -> None:
    """从 usage_metadata 拆出命中/未命中的缓存 token（input - cache_read）。"""
    from ubismart.llm.router import _usage_of

    class _Cached:
        """带缓存命中明细的 usage 桩。"""
        usage_metadata = {
            "input_tokens": 100,
            "output_tokens": 10,
            "input_token_details": {"cache_read": 80},
        }

    assert _usage_of(_Cached()) == (100, 10, 80, 20)


def test_usage_of_keeps_zero_when_provider_has_no_cache() -> None:
    """provider 不报缓存字段时，命中/未命中都记 0。"""
    from ubismart.llm.router import _usage_of

    class _Plain:
        """不含缓存字段的 usage 桩。"""
        usage_metadata = {"input_tokens": 100, "output_tokens": 10}

    assert _usage_of(_Plain()) == (100, 10, 0, 0)


def test_rate_limiter_accumulates_cache_tokens() -> None:
    """缓存 token 同时累加到 run 级与 provider 级统计。"""
    limiter = RateLimitCoordinator()
    limiter.record_usage(
        "k",
        input_tokens=100,
        output_tokens=10,
        run_id="r",
        cache_hit_tokens=80,
        cache_miss_tokens=20,
    )
    usage = limiter.run_usage("r")
    assert usage["cache_hit_tokens"] == 80
    assert usage["cache_miss_tokens"] == 20
    assert usage["providers"]["k"]["cache_hit_tokens"] == 80


def test_governor_limits_concurrent_llm_calls() -> None:
    """并发上限为 1 时第二次调用被挡在门外，释放后才放行。"""
    from ubismart.platform.concurrency import ConcurrencyGovernor

    class _BlockingProvider(_Provider):
        """首次调用会阻塞，直到外部释放。"""
        def __init__(self) -> None:
            """初始化启动/释放事件。"""
            super().__init__("p")
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def ainvoke(self, messages, config=None, **kwargs):
            """通知已启动并等待释放。"""
            self.started.set()
            await self.release.wait()
            return "ok"

    async def scenario() -> None:
        """并发两次调用，验证并发上限为 1 时被串行化。"""
        provider = _BlockingProvider()
        governor = ConcurrencyGovernor(
            Settings(
                _env_file=None,
                concurrency_llm_per_provider=1,
                concurrency_llm_global=1,
            )
        )
        router = ProviderRouter(
            [provider],
            ["p"],
            ["key-p"],
            limiter=RateLimitCoordinator(base_cooldown=0.01, max_cooldown=0.05),
            max_wait_s=0.1,
            governor=governor,
            acquire_timeout_s=0.5,
        )

        first = asyncio.create_task(router.ainvoke([]))
        await provider.started.wait()
        second = asyncio.create_task(router.ainvoke([]))
        await asyncio.sleep(0.02)
        assert not second.done()
        assert governor.llm_pool("p").in_flight == 1

        provider.release.set()
        await asyncio.gather(first, second)
        assert governor.llm_pool("p").in_flight == 0

    asyncio.run(scenario())


def test_aimd_shrinks_on_429_and_recovers_on_success() -> None:
    """遇到 429 并发上限减半（4→2），成功后加一（2→3）。"""
    from ubismart.platform.concurrency import ConcurrencyGovernor

    async def scenario() -> tuple[int, int]:
        """先触发 429 再成功，验证 AIMD 收缩与恢复。"""
        provider = _Provider("p", error=_RateLimit("429"))
        governor = ConcurrencyGovernor(
            Settings(
                _env_file=None,
                concurrency_llm_per_provider=4,
                concurrency_llm_global=8,
                llm_aimd_min=1,
                llm_aimd_max=8,
            )
        )
        limiter = RateLimitCoordinator(base_cooldown=0.01, max_cooldown=0.05)
        router = ProviderRouter(
            [provider],
            ["p"],
            ["key-p"],
            limiter=limiter,
            max_wait_s=0.01,
            governor=governor,
            acquire_timeout_s=0.5,
            aimd_min=1,
            aimd_max=8,
        )

        with pytest.raises(ProviderUnavailableError):
            await router.ainvoke([])
        after_429 = governor.llm_pool("p").limit
        assert limiter.concurrency_limit("key-p") == 2

        provider.error = None
        await asyncio.sleep(0.02)  # 等冷却结束
        await router.ainvoke([])
        after_success = governor.llm_pool("p").limit
        assert limiter.concurrency_limit("key-p") == 3
        return after_429, after_success

    after_429, after_success = asyncio.run(scenario())
    assert after_429 == 2
    assert after_success == 3


def test_usage_accounting_failure_does_not_fail_a_successful_call(
    monkeypatch,
) -> None:
    """记账是诊断数据；写盘失败不能把已经成功的模型调用判成 provider 故障。"""
    router, _ = _router(_Provider("primary", text="ok", usage=(10, 2)))

    def boom(*args, **kwargs):
        """模拟记账写盘失败。"""
        raise OSError("disk full")

    monkeypatch.setattr(router, "_record_usage", boom)
    monkeypatch.setattr(router._limiter, "record_success", boom)

    result = asyncio.run(router.ainvoke([]))

    assert result.content == "ok"
