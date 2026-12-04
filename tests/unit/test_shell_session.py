"""常驻 shell 的 sentinel 分帧解析。"""

from __future__ import annotations

import threading

import pytest

from ubismart.sandbox import wsl_exec
from ubismart.sandbox.wsl_exec import (
    ExecResult,
    _parse_session_output,
    _SessionError,
    _ShellSessionPool,
)


def test_parses_stdout_stderr_and_exit_code() -> None:
    """sentinel 分帧能解析 stdout、stderr 与退出码，并丢弃前缀噪声。"""
    token = "abc123"
    raw = (
        b"shell noise\n"
        b"\n__AGENT_OUT_abc123__\nhello\n"
        b"\n__AGENT_ERR_abc123__\noops\n"
        b"\n__AGENT_END_abc123__:3\n"
    )

    assert _parse_session_output(raw, token) == ("hello\n", "oops\n", 3)


def test_missing_end_marker_returns_none() -> None:
    """缺少 END 标记时解析返回 None，表示帧不完整。"""
    token = "abc123"
    raw = b"\n__AGENT_OUT_abc123__\nhello\n"

    assert _parse_session_output(raw, token) is None


class _FakeSession:
    """记录创建次数并模拟可复用的 shell 会话。"""
    created = 0

    def __init__(self, argv: list[str]) -> None:
        """统计创建次数并初始化存活与关闭状态。"""
        type(self).created += 1
        self.argv = argv
        self._alive = True
        self.closed = False

    def alive(self) -> bool:
        """报告会话是否存活。"""
        return self._alive

    def run(
        self,
        script: str,
        *,
        wall: int,
        command: str,
        capture_limit: int = 0,
    ) -> ExecResult:
        """返回把命令当作输出的成功结果。"""
        return ExecResult(
            command=command,
            exit_code=0,
            stdout=command,
            stderr="",
            duration_ms=1,
        )

    def close(self) -> None:
        """标记会话关闭并置为不存活。"""
        self.closed = True
        self._alive = False


def test_pool_reuses_an_idle_session(monkeypatch) -> None:
    """池复用空闲会话，两次运行只创建一个会话。"""
    _FakeSession.created = 0
    monkeypatch.setattr(wsl_exec, "_ShellSession", _FakeSession)
    pool = _ShellSessionPool(["bash"], 2)

    first = pool.run("script", wall=1, command="a")
    second = pool.run("script", wall=1, command="b")

    assert first.stdout == "a"
    assert second.stdout == "b"
    assert _FakeSession.created == 1
    pool.close()


def test_pool_discards_a_dead_session(monkeypatch) -> None:
    """死会话会被丢弃并新建，因而创建两次。"""
    _FakeSession.created = 0

    class _DeadSession(_FakeSession):
        """alive 恒为 False 的死会话桩。"""
        def alive(self) -> bool:
            """始终报告不存活。"""
            return False

    monkeypatch.setattr(wsl_exec, "_ShellSession", _DeadSession)
    pool = _ShellSessionPool(["bash"], 2)

    pool.run("script", wall=1, command="a")
    pool.run("script", wall=1, command="b")

    assert _DeadSession.created == 2


def test_pool_rejects_commands_after_close() -> None:
    """池关闭后拒绝新命令。"""
    pool = _ShellSessionPool(["bash"], 1)
    pool.close()

    with pytest.raises(_SessionError, match="已关闭"):
        pool.run("script", wall=1, command="a")


def test_pool_close_also_closes_active_sessions(monkeypatch) -> None:
    """关闭池会唤醒并关闭正在执行的会话，且不阻塞。"""
    started = threading.Event()
    release = threading.Event()

    class _BlockingSession(_FakeSession):
        """执行时阻塞到外部释放，用于模拟活跃会话。"""
        def run(
            self,
            script: str,
            *,
            wall: int,
            command: str,
            capture_limit: int = 0,
        ) -> ExecResult:
            """置位 started 并等待 release，随后返回成功结果。"""
            started.set()
            release.wait(2)
            return super().run(
                script,
                wall=wall,
                command=command,
                capture_limit=capture_limit,
            )

    monkeypatch.setattr(wsl_exec, "_ShellSession", _BlockingSession)
    pool = _ShellSessionPool(["bash"], 1)
    outcome: list[ExecResult] = []

    def worker() -> None:
        """在后台线程执行一次池命令并收集结果。"""
        outcome.append(pool.run("script", wall=1, command="a"))

    thread = threading.Thread(target=worker)
    thread.start()
    assert started.wait(2)
    pool.close()
    release.set()
    thread.join(2)

    assert not thread.is_alive()
    assert outcome and outcome[0].stdout == "a"
