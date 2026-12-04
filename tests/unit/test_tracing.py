"""追踪元数据。

凭据有效与否是环境问题，但**元数据挂载**是代码问题：
它决定 trace 能不能按会话/工作区筛选，也决定有没有把敏感内容捎带出去。
"""

from __future__ import annotations

import pytest

from ubismart.config import Settings
from ubismart.runtime import AgentRuntime


def _runtime(**overrides) -> AgentRuntime:
    """构造指定工作区的 AgentRuntime，支持覆盖配置。"""
    return AgentRuntime(
        Settings(_env_file=None, **overrides), workspace="/mnt/d/proj"
    )


def test_metadata_carries_run_context() -> None:
    """追踪元数据要带上 thread/工作区/写权限/审批模式/模型，才能按会话筛选 trace。"""
    meta = _runtime()._trace_metadata("abc123")
    assert meta["thread_id"] == "abc123"
    assert meta["workspace"] == "/mnt/d/proj"
    assert meta["allow_write"] is False
    assert meta["approval_mode"] == "ask"
    assert "model" in meta


def test_metadata_reflects_write_permission() -> None:
    """`allow_write` 要忠实反映运行时权限，供事后按写权限切分 trace。"""
    assert _runtime()._trace_metadata("t")["allow_write"] is False
    assert AgentRuntime(
        Settings(_env_file=None), workspace="/mnt/d/proj", allow_write=True
    )._trace_metadata("t")["allow_write"] is True


def test_metadata_does_not_leak_prompts_or_file_contents() -> None:
    """追踪数据会离开本机，只放标识与开关，不放提示词或代码。"""
    meta = _runtime()._trace_metadata("abc")
    assert set(meta) == {
        "thread_id",
        "workspace",
        "model",
        "allow_write",
        "approval_mode",
        "verify",
        "persistent",
        "orchestrator",
    }


def test_verify_metadata_shows_auto_when_not_overridden() -> None:
    """未显式指定验证命令时记为 `auto`；自定义命令则原样透传。"""
    assert _runtime()._trace_metadata("t")["verify"] == "auto"
    assert _runtime(verify_command="make test")._trace_metadata("t")["verify"] == "make test"


def test_persistent_flag_reflects_checkpoint_mode() -> None:
    """checkpoint 用 `:memory:` 时 `persistent` 应为 False，否则跨进程不可恢复。"""
    assert _runtime()._trace_metadata("t")["persistent"] is True
    assert _runtime(checkpoint_path=":memory:")._trace_metadata("t")["persistent"] is False


@pytest.mark.parametrize("mode", ["ask", "approve", "deny"])
def test_approval_mode_is_propagated(mode: str) -> None:
    """三种审批模式（ask/approve/deny）都必须原样进入追踪元数据。"""
    assert AgentRuntime(
        Settings(_env_file=None), workspace="/mnt/d/proj", approval_mode=mode
    )._trace_metadata("t")["approval_mode"] == mode
