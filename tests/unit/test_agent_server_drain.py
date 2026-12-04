"""P1-5：A3 收到 SIGTERM 后的优雅 drain。

drain 的边界：停止接新运行，等待进行中的运行自然结束；超过
`AGENT_DRAIN_TIMEOUT_S` 仍未结束才取消。取消不是常规路径，所以要验证
它确实发生、且 `/readyz` 提前摘流量。
"""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from ubismart.agent_protocol import AgentContext
from ubismart.config import Settings
from ubismart.events import RunFinished, RunStarted
from ubismart.servers import agent_server
from ubismart.servers.agent_server_support import RunState


class _HangingRuntime:
    """`run` 永不结束的运行时，用来模拟收到 SIGTERM 时仍有长跑任务。"""

    instances: list[_HangingRuntime] = []

    def __init__(self, *args, **kwargs) -> None:
        """登记实例并初始化关闭标记。"""
        self.closed = False
        _HangingRuntime.instances.append(self)

    async def run(self, prompt: str, *, thread_id: str):
        """先产出 RunStarted，随后永久等待以模拟长跑。"""
        yield RunStarted(thread_id=thread_id)
        await asyncio.Event().wait()  # 永不结束，模拟长跑

    async def resume(self, thread_id: str, decisions: dict[str, bool]):
        """直接产出一条恢复完成事件。"""
        yield RunFinished(thread_id=thread_id, answer="resumed")

    async def aclose(self) -> None:
        """标记运行时已关闭。"""
        self.closed = True


class _HealthSandbox:
    """健康检查恒为通过的沙箱桩。"""

    def health(self) -> bool:
        """始终报告健康。"""
        return True


def _settings(tmp_path) -> Settings:
    """构造使用临时目录与内存检查点的测试配置。"""
    return Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
        agent_data_root=str(tmp_path / "agent"),
    )


def _app(tmp_path):
    """创建注入永不结束 runtime 的 agent 应用。"""
    return agent_server.create_agent_app(
        _settings(tmp_path),
        token="tok",
        runtime_factory=_HangingRuntime,
    )


def _headers() -> dict[str, str]:
    """构造带 token 与上下文头的鉴权请求头。"""
    return {
        "Authorization": "Bearer tok",
        "X-Agent-Context": AgentContext(workspace="/tmp/ws").to_header(),
    }


def _sandbox(monkeypatch) -> None:
    """把沙箱构造替换为健康桩，避免启动 WSL。"""
    monkeypatch.setattr(
        "ubismart.sandbox.backend.build_sandbox",
        lambda settings: _HealthSandbox(),
    )


def test_draining_rejects_new_runs_and_marks_not_ready(
    tmp_path, monkeypatch
) -> None:
    """drain 期间新运行/恢复返回 503，`/readyz` 摘流量，但读接口仍放行。"""
    _sandbox(monkeypatch)
    app = _app(tmp_path)
    client = TestClient(app)
    app.state.draining = True

    run = client.post(
        "/v1/runs", headers=_headers(), json={"prompt": "hi", "thread_id": "t"}
    )
    assert run.status_code == 503
    assert run.json()["detail"]["code"] == "agent.draining"

    resume = client.post(
        "/v1/resume/t",
        headers=_headers(),
        json={"decisions": {}},
    )
    assert resume.status_code == 503

    ready = client.get("/readyz", headers=_headers())
    assert ready.status_code == 503
    assert ready.json()["checks"] == {
        "sandbox": "ok",
        "checkpoint": "in_memory",
        "draining": "true",
    }
    # 读接口不拦：存量会话仍可被观察。
    status = client.get("/v1/status/t", headers=_headers())
    assert status.status_code == 200


def test_drain_cancels_runs_that_exceed_deadline(tmp_path) -> None:
    """超过 drain 截止时间仍未结束的运行会被取消，并计入统计。"""
    app = _app(tmp_path)

    async def scenario():
        """登记一个长跑任务并在零截止时间下执行 drain。"""
        async def runner() -> None:
            """永久等待，模拟无法按时结束的运行。"""
            await asyncio.Event().wait()

        task = asyncio.create_task(runner())
        state = RunState(
            key=("t", "thread"), thread_id="thread", runtime=None, task=task
        )
        app.state.states[("t", "thread")] = state
        result = await app.state.drain(0)
        await asyncio.sleep(0)
        return result, task

    result, task = asyncio.run(scenario())
    assert result == {"pending": 1, "cancelled": 1, "completed": 0}
    assert task.cancelled()


def test_drain_waits_for_runs_that_finish_in_time(tmp_path) -> None:
    """在截止时间内自然完成的运行直接记为 completed，不取消。"""
    app = _app(tmp_path)

    async def scenario():
        """登记一个会自然完成的任务并等待 drain。"""
        state = RunState(
            key=("t", "f"), thread_id="f", runtime=None
        )
        app.state.states[("t", "f")] = state

        async def finish() -> None:
            """短暂延迟后把任务标记为完成。"""
            await asyncio.sleep(0.05)
            state.done = True

        state.task = asyncio.create_task(finish())
        return await app.state.drain(5)

    result = asyncio.run(scenario())
    assert result == {"pending": 0, "cancelled": 0, "completed": 1}
