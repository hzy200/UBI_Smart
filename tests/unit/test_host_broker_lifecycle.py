"""A2L 生命周期：单实例、暂停/离线、随客户端启停。"""

from __future__ import annotations

import json
import os

from ubismart.host_broker.lifecycle import (
    STATE_OFFLINE,
    STATE_PAUSED,
    STATE_RUNNING,
    STATE_STOPPED,
    BrokerLifecycle,
)


def test_start_stop_and_single_instance(tmp_path) -> None:
    """同一把锁只允许一个实例启动；首个实例停止后锁释放，第二个才能接管。"""
    lock = tmp_path / "a2l.lock"
    first = BrokerLifecycle(lock, client_id="c-1")
    second = BrokerLifecycle(lock, client_id="c-2")

    assert first.start() is True
    assert first.state == STATE_RUNNING
    assert second.start() is False
    assert second.state == STATE_STOPPED

    first.stop()
    assert first.state == STATE_STOPPED
    assert second.start() is True
    second.stop()


def test_pause_resume_and_offline(tmp_path) -> None:
    """暂停/离线期间 `can_serve` 为 False，恢复在线后才能继续服务。"""
    lifecycle = BrokerLifecycle(tmp_path / "a2l.lock")
    assert lifecycle.start() is True
    assert lifecycle.can_serve() is True

    lifecycle.pause()
    assert lifecycle.state == STATE_PAUSED
    assert lifecycle.can_serve() is False
    lifecycle.resume()
    assert lifecycle.state == STATE_RUNNING

    lifecycle.mark_offline()
    assert lifecycle.state == STATE_OFFLINE
    assert lifecycle.can_serve() is False
    lifecycle.mark_online()
    assert lifecycle.state == STATE_RUNNING
    lifecycle.stop()


def test_stale_lock_is_recovered(tmp_path) -> None:
    """锁文件里的 pid 已不存在（崩溃残留）时，应判定为陈旧锁并允许启动。"""
    lock = tmp_path / "a2l.lock"
    lock.write_text(
        json.dumps({"pid": 999_999_999, "client_id": "stale"}),
        encoding="utf-8",
    )
    lifecycle = BrokerLifecycle(lock)
    assert lifecycle.start() is True
    assert lifecycle.can_serve() is True
    lifecycle.stop()


def test_snapshot_reports_no_system_service(tmp_path) -> None:
    """快照如实反映运行态：当前 pid、client_id 与锁路径，而非注册为系统服务。"""
    lifecycle = BrokerLifecycle(tmp_path / "a2l.lock", client_id="c-1")
    lifecycle.start()
    snapshot = lifecycle.snapshot()
    assert snapshot.state == STATE_RUNNING
    assert snapshot.serving is True
    assert snapshot.client_id == "c-1"
    assert snapshot.pid == os.getpid()
    assert snapshot.lock_path.endswith("a2l.lock")
    lifecycle.stop()
