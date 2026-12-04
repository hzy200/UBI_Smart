"""verify 节点的短路契约（不依赖 WSL）。

verify 只在**本步改过东西**（`dirty`）时才跑测试：只读探索跑一遍 pytest 纯属浪费。
这条短路是 A4「shell 变更也要触发验证」的消费端 —— 这里把契约钉住。
"""

from __future__ import annotations

from ubismart.config import Settings
from ubismart.graph.nodes.verify import make_verify_node
from ubismart.sandbox.wsl_exec import ExecResult
from ubismart.tools.testrun import run_verification


class _FakeSandbox:
    """记录被调用次数；任何 `run` 都返回空输出（探测不到测试命令）。"""

    def __init__(self) -> None:
        """初始化设置、调用计数与超时记录列表。"""
        self.settings = Settings(_env_file=None, wsl_workspace="/ws")
        self.runs = 0
        self.timeouts: list[int | None] = []

    def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: int | None = None,
        capture_limit: int | None = None,
    ) -> ExecResult:
        """记录调用次数与超时，并返回空输出以模拟探测不到测试命令。"""
        self.runs += 1
        self.timeouts.append(timeout)
        return ExecResult(command=command, exit_code=0, stdout="", stderr="", duration_ms=1)

    # 桩件刻意不做缓存：这里要数的就是 `run` 的调用次数。
    def cached_probe(self, key: str, producer):
        """直接调用 producer，跳过缓存以便统计真实调用。"""
        return producer()

    def forget_probe(self, key: str) -> None:
        """空操作的缓存失效桩。"""
        return None


def test_clean_step_skips_verification() -> None:
    """本步没改过东西时直接返回空验证结果，不执行任何命令。"""
    sandbox = _FakeSandbox()
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node({"dirty": False}, None)  # type: ignore[arg-type]
    assert out == {"verification": {}}
    assert sandbox.runs == 0  # 一个字节的命令都没跑


def test_dirty_step_attempts_verification() -> None:
    """有改动就会去探测/执行验证；探测不到命令时记 not_configured。"""
    sandbox = _FakeSandbox()
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node({"dirty": True}, None)  # type: ignore[arg-type]
    assert sandbox.runs >= 1  # 确实去探测/执行了验证命令
    assert out["verification"]["status"] == "not_configured"


class _BrokenSandbox(_FakeSandbox):
    """run 一律抛出 WSL 缺失错误的沙箱桩。"""

    def run(self, *args, **kwargs):  # noqa: ANN002, ANN003
        """抛出模拟的 wsl.exe 缺失异常。"""
        raise RuntimeError("wsl.exe: 系统找不到指定的文件")


def test_verification_uses_the_dedicated_timeout() -> None:
    """验证执行使用 `verify_timeout` 的专用超时，而非默认工具超时。"""
    sandbox = _FakeSandbox()
    sandbox.settings = Settings(
        _env_file=None,
        wsl_workspace="/ws",
        verify_command="pytest",
        verify_timeout=123,
    )

    run_verification(sandbox, "/ws")  # type: ignore[arg-type]

    assert 123 in sandbox.timeouts


def test_environment_failure_is_reported_not_fatal() -> None:
    """沙箱不可用记为 error 并保留原始错误摘要，不抛异常打断运行。"""
    node = make_verify_node(_BrokenSandbox())  # type: ignore[arg-type]

    out = node({"dirty": True}, None)  # type: ignore[arg-type]

    assert out["verification"]["status"] == "error"
    assert "wsl.exe" in out["verification"]["summary"]
    assert out["verification"]["kind"] == "none"


def test_verify_disabled_short_circuits() -> None:
    """关闭验证后即使有改动也不执行命令。"""
    sandbox = _FakeSandbox()
    sandbox.settings = Settings(_env_file=None, wsl_workspace="/ws", verify_enabled=False)
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node({"dirty": True}, None)  # type: ignore[arg-type]
    assert out == {"verification": {}}
    assert sandbox.runs == 0


# ---------------- 多步任务的验证范围 ----------------

def test_a_non_final_implement_step_skips_full_verification() -> None:
    """早期实现步只完成了一部分，全量套件必然被后续步骤卡住。"""
    sandbox = _FakeSandbox()
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node(
        {
            "dirty": True,
            "plan": ["实现1", "实现2", "验证"],
            "plan_kinds": ["implement", "implement", "verify"],
            "step_idx": 0,
        },
        None,
    )
    assert out == {"verification": {}}
    assert sandbox.runs == 0


def test_the_final_implement_step_still_verifies() -> None:
    """最后一个 implement 步要跑验证（前面的实现步可以延后）。"""
    sandbox = _FakeSandbox()
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node(
        {
            "dirty": True,
            "plan": ["实现1", "实现2"],
            "plan_kinds": ["implement", "implement"],
            "step_idx": 1,
        },
        None,
    )
    assert out["verification"]["status"] == "not_configured"
    assert sandbox.runs >= 1


def test_a_verify_step_runs_even_when_not_last() -> None:
    """显式的 verify 步骤无论是否最后一步都要执行验证。"""
    sandbox = _FakeSandbox()
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node(
        {
            "dirty": True,
            "plan": ["验证", "收尾"],
            "plan_kinds": ["verify", "verify"],
            "step_idx": 0,
        },
        None,
    )
    assert out["verification"]["status"] == "not_configured"
    assert sandbox.runs >= 1


def test_a_verify_step_runs_without_new_changes() -> None:
    """最终验证步的职责就是跑全量，不该因为 dirty=False 被短路。"""
    sandbox = _FakeSandbox()
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node(
        {
            "dirty": False,
            "plan": ["实现", "验证"],
            "plan_kinds": ["implement", "verify"],
            "step_idx": 1,
        },
        None,
    )
    assert out["verification"]["status"] == "not_configured"
    assert sandbox.runs >= 1


def test_pending_verification_runs_even_without_dirty() -> None:
    """编排合并过补丁：主 agent 只读也必须验证合并结果。"""
    sandbox = _FakeSandbox()
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node(
        {
            "dirty": False,
            "pending_verification": True,
            "plan": ["收尾"],
            "plan_kinds": ["explore"],
            "step_idx": 0,
        },
        None,
    )
    assert out["verification"]["status"] == "not_configured"
    assert out["pending_verification"] is False
    assert sandbox.runs >= 1


def test_failed_pending_verification_marks_fix_eligible(monkeypatch) -> None:
    """合并补丁后的验证失败会标记为可修复，并清掉 pending。"""
    from ubismart.tools.testrun import VerifyResult as _VR
    monkeypatch.setattr(
        "ubismart.graph.nodes.verify.run_verification",
        lambda *args, **kwargs: _VR(status="failed", summary="boom"),
    )
    node = make_verify_node(_FakeSandbox())  # type: ignore[arg-type]

    out = node(
        {"dirty": True, "pending_verification": True},
        None,
    )

    assert out["verification"]["status"] == "failed"
    assert out["pending_verification"] is False
    assert out["orchestrator_fix_eligible"] is True
    assert out["orchestrator_fix_mode"] is False


def test_failed_non_pending_verification_is_not_fix_eligible(monkeypatch) -> None:
    """非合并触发（pending=False）的普通验证失败不进入修复资格。"""
    from ubismart.tools.testrun import VerifyResult as _VR
    monkeypatch.setattr(
        "ubismart.graph.nodes.verify.run_verification",
        lambda *args, **kwargs: _VR(status="failed", summary="boom"),
    )
    node = make_verify_node(_FakeSandbox())  # type: ignore[arg-type]

    out = node({"dirty": True, "pending_verification": False}, None)

    assert out["orchestrator_fix_eligible"] is False


def test_passing_pending_verification_is_not_fix_eligible(monkeypatch) -> None:
    """合并后的验证通过时不需要修复资格。"""
    from ubismart.tools.testrun import VerifyResult as _VR
    monkeypatch.setattr(
        "ubismart.graph.nodes.verify.run_verification",
        lambda *args, **kwargs: _VR(status="ok", summary="ok"),
    )
    node = make_verify_node(_FakeSandbox())  # type: ignore[arg-type]

    out = node({"dirty": True, "pending_verification": True}, None)

    assert out["orchestrator_fix_eligible"] is False


def test_pending_verification_waits_for_the_final_step() -> None:
    """非最终步仍应延后全量验证，但 pending 要留到最终步。"""
    sandbox = _FakeSandbox()
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node(
        {
            "dirty": False,
            "pending_verification": True,
            "plan": ["实现1", "实现2"],
            "plan_kinds": ["implement", "implement"],
            "step_idx": 0,
        },
        None,
    )
    assert out == {"verification": {}}
    assert sandbox.runs == 0


def test_disabling_verification_clears_pending() -> None:
    """验证关闭时连带清掉 pending 标记，避免遗留待验证状态。"""
    sandbox = _FakeSandbox()
    sandbox.settings = Settings(
        _env_file=None, wsl_workspace="/ws", verify_enabled=False
    )
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node({"dirty": False, "pending_verification": True}, None)
    assert out == {"verification": {}, "pending_verification": False}


def test_verify_only_final_can_be_disabled() -> None:
    """关掉「只验最终步」后，中间实现步也会执行验证。"""
    sandbox = _FakeSandbox()
    sandbox.settings = Settings(
        _env_file=None, wsl_workspace="/ws", verify_only_final=False
    )
    node = make_verify_node(sandbox)  # type: ignore[arg-type]
    out = node(
        {
            "dirty": True,
            "plan": ["实现1", "实现2"],
            "plan_kinds": ["implement", "implement"],
            "step_idx": 0,
        },
        None,
    )
    assert out["verification"]["status"] == "not_configured"
    assert sandbox.runs >= 1


def test_verification_timeout_is_an_error_not_a_failed_test() -> None:
    """测试命令超时不是断言失败；应走 error 收尾而不是 repair。"""
    sandbox = _ScriptedSandbox(
        [
            ExecResult(
                command="python3 -m pytest -q",
                exit_code=124,
                stdout="",
                stderr="",
                duration_ms=1,
                timed_out=True,
            )
        ]
    )

    out = make_verify_node(sandbox)(  # type: ignore[arg-type]
        {
            "dirty": True,
            "plan": ["实现"],
            "plan_kinds": ["implement"],
            "step_idx": 0,
        },
        None,
    )

    assert out["verification"]["status"] == "error"
    assert out["verification"]["timed_out"] is True
    assert out["verification"]["issues"] == []


# ---------------- 失败签名、停滞检测与测试选择 ----------------

_PROBE = "HAS pytest\nDIR tests\nHAS python\n"


class _ScriptedSandbox(_FakeSandbox):
    """探测返回 pytest；后续按脚本返回测试结果。"""

    def __init__(self, results: list[ExecResult]) -> None:
        """初始化结果脚本与命令记录列表。"""
        super().__init__()
        self.results = list(results)
        self.commands: list[str] = []

    def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: int | None = None,
        capture_limit: int | None = None,
    ) -> ExecResult:
        """记录命令；探测命令返回预置探测输出，其余按脚本依次弹出结果。"""
        self.commands.append(command)
        if command.startswith("for f in"):
            return ExecResult(
                command=command, exit_code=0, stdout=_PROBE, stderr="", duration_ms=1
            )
        return self.results.pop(0)

    def pytest_commands(self) -> list[str]:
        """返回已执行的 pytest 命令列表。"""
        return [c for c in self.commands if c.startswith("python3 -m pytest")]


def _failed(command: str, test_id: str, message: str = "AssertionError: 1 == 2") -> ExecResult:
    """构造一条失败测试结果的 ExecResult。"""
    return ExecResult(
        command=command,
        exit_code=1,
        stdout=f"FAILED {test_id} - {message}\n1 failed in 0.01s\n",
        stderr="",
        duration_ms=1,
    )


def _passed(command: str) -> ExecResult:
    """构造一条通过测试结果的 ExecResult。"""
    return ExecResult(
        command=command, exit_code=0, stdout="1 passed in 0.01s\n", stderr="", duration_ms=1
    )


def test_repair_reruns_only_the_failed_test_and_detects_stagnation() -> None:
    """修复轮只重跑上次失败用例；同一失败再次出现时停滞计数加一。"""
    test_id = "tests/test_discount.py::test_net"
    sandbox = _ScriptedSandbox(
        [_failed("full", test_id), _failed("selected", test_id)]
    )
    node = make_verify_node(sandbox)  # type: ignore[arg-type]

    first = node({"dirty": True}, None)  # type: ignore[arg-type]
    assert first["verification"]["failed_tests"] == [test_id]
    assert first["same_failure_count"] == 0

    second = node(
        {
            "dirty": True,
            "retry": 1,
            "verification": first["verification"],
            "same_failure_count": 0,
        },
        None,
    )
    assert second["same_failure_count"] == 1
    assert sandbox.pytest_commands() == [
        "python3 -m pytest -q",
        f"python3 -m pytest -q {test_id}",
    ]


def test_selected_pass_is_confirmed_by_a_full_run() -> None:
    """选中用例通过后必须再跑一次全量确认，避免掩盖其他失败。"""
    first_test = "tests/test_discount.py::test_net"
    other_test = "tests/test_core.py::test_other"
    sandbox = _ScriptedSandbox(
        [
            _failed("full", first_test),
            _passed("selected"),
            _failed("full-again", other_test, "KeyError: 'x'"),
        ]
    )
    node = make_verify_node(sandbox)  # type: ignore[arg-type]

    first = node({"dirty": True}, None)  # type: ignore[arg-type]
    second = node(
        {
            "dirty": True,
            "retry": 1,
            "verification": first["verification"],
            "same_failure_count": 0,
        },
        None,
    )

    commands = sandbox.pytest_commands()
    assert commands[1].endswith(first_test)
    assert commands[2] == "python3 -m pytest -q"
    assert second["verification"]["status"] == "failed"
    assert second["verification"]["failed_tests"] == [other_test]
    assert second["verification"]["scope"] == "full"


def test_stagnation_survives_a_replan_that_clears_the_verification() -> None:
    """replan 清空 verification 后，仍要能判断「还是同一个失败」。"""
    test_id = "tests/test_discount.py::test_net"
    sandbox = _ScriptedSandbox(
        [_failed("full", test_id), _failed("after-replan", test_id)]
    )
    node = make_verify_node(sandbox)  # type: ignore[arg-type]

    first = node({"dirty": True}, None)  # type: ignore[arg-type]
    # replan 只清 verification；last_failure_signature / same_failure_count 保留
    second = node(
        {
            "dirty": True,
            "retry": 1,
            "verification": {},
            "same_failure_count": 1,
            "last_failure_signature": first["last_failure_signature"],
        },
        None,
    )
    assert second["same_failure_count"] == 2
    assert second["last_failure_signature"] == first["last_failure_signature"]


def test_a_changed_failure_signature_resets_the_stagnation_counter() -> None:
    """失败签名变化说明换了失败点，停滞计数归零。"""
    first_test = "tests/test_discount.py::test_net"
    other_test = "tests/test_core.py::test_other"
    sandbox = _ScriptedSandbox(
        [_failed("full", first_test), _failed("selected", other_test)]
    )
    node = make_verify_node(sandbox)  # type: ignore[arg-type]

    first = node({"dirty": True}, None)  # type: ignore[arg-type]
    second = node(
        {
            "dirty": True,
            "retry": 1,
            "verification": first["verification"],
            "same_failure_count": 1,
        },
        None,
    )
    assert second["same_failure_count"] == 0
