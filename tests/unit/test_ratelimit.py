"""跨进程限流状态：两个 coordinator 共享同一个 JSON 文件。"""

from __future__ import annotations

import time

import pytest

from ubismart.llm.ratelimit import RateLimitCoordinator


def _pair(tmp_path) -> tuple[RateLimitCoordinator, RateLimitCoordinator]:
    """两个指向同一文件的 coordinator，用来模拟跨进程共享状态。"""
    path = tmp_path / "rate_limits.json"
    return (
        RateLimitCoordinator(path=path),
        RateLimitCoordinator(path=path),
    )


def test_concurrency_limit_is_shared_across_processes(tmp_path) -> None:
    """两个 coordinator 共享同一 JSON 文件：一处降并发另一处立即可见。"""
    first, second = _pair(tmp_path)

    assert first.record_concurrency("provider-a", 2) == 2
    assert second.concurrency_limit("provider-a") == 2

    # 另一个进程进一步降并发，第一个进程也能看到。
    second.record_concurrency("provider-a", 1)
    assert first.concurrency_limit("provider-a") == 1


def test_provider_cooldown_is_visible_across_processes(tmp_path) -> None:
    """一个进程记录的限流冷却，另一个进程查询到剩余冷却时间。"""
    first, second = _pair(tmp_path)

    first.record_rate_limit("provider-a", retry_after=5)

    assert second.remaining("provider-a") > 4
    time.sleep(0.02)
    assert first.remaining("provider-a") > 4


def test_success_clears_the_shared_cooldown(tmp_path) -> None:
    """一次成功调用清除共享冷却，所有进程恢复可用。"""
    first, second = _pair(tmp_path)
    first.record_rate_limit("provider-a", retry_after=5)
    time.sleep(0.02)

    second.record_success("provider-a")

    assert first.remaining("provider-a") == 0


def test_global_block_is_shared(tmp_path) -> None:
    """全局熔断对两个 coordinator 同时生效。"""
    first, second = _pair(tmp_path)

    first.block_all(5)

    assert second.global_remaining() > 4


def test_usage_is_accumulated_across_processes(tmp_path) -> None:
    """token/成本用量跨进程累加，查询侧拿到合计值。"""
    first, second = _pair(tmp_path)

    first.record_usage(
        "provider-a", input_tokens=10, output_tokens=5, cost_usd=0.01
    )
    second.record_usage(
        "provider-a", input_tokens=20, output_tokens=5, cost_usd=0.02
    )

    usage = first.usage("provider-a")
    assert usage["input_tokens"] == 30
    assert usage["output_tokens"] == 10
    assert usage["cost_usd"] == pytest.approx(0.03)


def test_start_run_can_reset_the_previous_run(tmp_path) -> None:
    """同一 thread 的第二轮 run 不能继承上一轮的用量。"""
    first, second = _pair(tmp_path)

    first.start_run("thread-1")
    first.record_usage(
        "provider-a", input_tokens=100, output_tokens=10, cost_usd=0.01,
        run_id="thread-1",
    )
    first.start_run("thread-1", reset=True)

    usage = second.run_usage("thread-1")
    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0
    assert usage["cost_usd"] == 0.0
    assert usage["started_at"] > 0

    first.record_usage(
        "provider-a", input_tokens=7, output_tokens=3, cost_usd=0.001,
        run_id="thread-1",
    )
    assert first.run_usage("thread-1")["input_tokens"] == 7


def test_resume_without_reset_keeps_the_usage(tmp_path) -> None:
    """不带 reset 的再次 start_run 视为续跑，保留上一轮用量。"""
    first, _second = _pair(tmp_path)
    first.start_run("thread-1")
    first.record_usage(
        "provider-a", input_tokens=100, output_tokens=10, run_id="thread-1"
    )

    first.start_run("thread-1")  # resume

    assert first.run_usage("thread-1")["input_tokens"] == 100


def test_old_runs_are_pruned(tmp_path, monkeypatch) -> None:
    """run 用量表有上限（MAX_RUNS），超出后淘汰最旧的，避免文件无限膨胀。"""
    import ubismart.llm.ratelimit as module

    monkeypatch.setattr(module, "MAX_RUNS", 3)
    coordinator = RateLimitCoordinator(path=tmp_path / "rate.json")
    for index in range(6):
        coordinator.start_run(f"run-{index}")

    assert len(coordinator._runs) <= 3
    assert "run-5" in coordinator._runs


def test_run_usage_is_reconciled_per_provider(tmp_path) -> None:
    """同一 run 下多个 provider 的用量合并统计，providers 集合记录来源。"""
    first, second = _pair(tmp_path)

    first.record_usage(
        "provider-a",
        input_tokens=10,
        output_tokens=5,
        cost_usd=0.01,
        run_id="run-1",
    )
    second.record_usage(
        "provider-b",
        input_tokens=20,
        output_tokens=10,
        cost_usd=0.02,
        run_id="run-1",
    )

    usage = first.run_usage("run-1")
    assert usage["input_tokens"] == 30
    assert usage["output_tokens"] == 15
    assert usage["cost_usd"] == pytest.approx(0.03)
    assert set(usage["providers"]) == {"provider-a", "provider-b"}


def test_session_usage_accumulates_across_run_resets(tmp_path) -> None:
    """会话累计不被 start_run(reset=True) 清零；run 用量仍然按轮清零。"""
    first, second = _pair(tmp_path)

    first.start_run("thread-1")
    first.record_usage(
        "provider-a",
        input_tokens=100,
        output_tokens=10,
        cost_usd=0.5,
        run_id="thread-1",
    )
    first.start_run("thread-1", reset=True)
    first.record_usage(
        "provider-a",
        input_tokens=7,
        output_tokens=3,
        cost_usd=0.1,
        run_id="thread-1",
    )

    assert first.run_usage("thread-1")["input_tokens"] == 7
    session = second.session_usage("thread-1")
    assert session["input_tokens"] == 107
    assert session["output_tokens"] == 13
    assert session["cost_usd"] == pytest.approx(0.6)


def test_session_usage_is_visible_to_another_coordinator(tmp_path) -> None:
    """会话累计用量写入共享文件，另一 coordinator 也能读到。"""
    first, second = _pair(tmp_path)
    first.record_usage(
        "provider-a", input_tokens=5, cost_usd=0.2, run_id="thread-9"
    )

    session = second.session_usage("thread-9")
    assert session["input_tokens"] == 5
    assert session["cost_usd"] == pytest.approx(0.2)


def test_reset_clears_sessions(tmp_path) -> None:
    """reset() 清空会话累计用量。"""
    first, _second = _pair(tmp_path)
    first.record_usage("provider-a", cost_usd=0.3, run_id="thread-1")

    first.reset()

    assert first.session_usage("thread-1")["cost_usd"] == 0.0


def test_reset_clears_the_shared_file(tmp_path) -> None:
    """reset() 同时清空共享文件里的冷却与全局熔断，另一进程立即可见。"""
    first, second = _pair(tmp_path)
    first.record_rate_limit("provider-a", retry_after=5)
    first.block_all(5)
    time.sleep(0.02)

    first.reset()

    assert second.remaining("provider-a") == 0
    assert second.global_remaining() == 0
