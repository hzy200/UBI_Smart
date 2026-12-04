"""委派的成本策略：仓库规模 → 是否允许、最多几次。

A/B 的教训是 38 个文件的任务也会拆 3–5 个子智能体。这里钉住分级规则与
「探测失败不误伤」的行为。
"""

from __future__ import annotations

from ubismart.agents.policy import (
    RepoProfile,
    delegation_policy,
    estimate_parallel_width,
    profile_workspace,
    should_orchestrate,
)
from ubismart.config import Settings
from ubismart.sandbox.wsl_exec import ExecResult


class _Sandbox:
    """`SandboxFs.count_files` 的假实现：回显根目录，并按组返回计数。"""

    def __init__(self, counts=None, *, ok: bool = True, raises: bool = False):
        """初始化计数、成败与抛错标志，并记录命令。"""
        self.counts = {"total": 38, "tests": 9} if counts is None else counts
        self.ok = ok
        self.raises = raises
        self.commands: list[str] = []

    def run(self, command: str, *, cwd: str | None = None) -> ExecResult:
        """按配置返回根目录或计数输出，可按需抛错/失败。"""
        self.commands.append(command)
        if self.raises:
            raise AssertionError("sandbox unavailable")
        stdout = ""
        if self.ok and command.strip().startswith("realpath -m -- "):
            stdout = command.strip().split("-- ", 1)[1].strip("'\"") + "\n"
        elif self.ok:
            stdout = "".join(f"{key}={value}\n" for key, value in self.counts.items())
        return ExecResult(
            command=command,
            exit_code=0 if self.ok else 1,
            stdout=stdout,
            stderr="",
            duration_ms=1,
        )


def _settings(**overrides) -> Settings:
    """构造默认开启 explore 的测试配置。"""
    values = {"explore_enabled": True}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_profile_parses_file_and_test_counts() -> None:
    """从沙箱输出解析出文件总数与测试文件数。"""
    profile = profile_workspace(
        _Sandbox({"total": 38, "tests": 12}), "/ws"  # type: ignore[arg-type]
    )
    assert profile == RepoProfile(file_count=38, test_file_count=12)


def test_profile_uses_one_traversal_call() -> None:
    """解析根 + 一次统计：不能退化成"每个 glob 一次 wsl.exe"。"""
    sandbox = _Sandbox({"total": 38, "tests": 12})
    profile_workspace(sandbox, "/ws")  # type: ignore[arg-type]
    assert len(sandbox.commands) == 2  # 1 次解析根 + 1 次统计
    assert "tests" in sandbox.commands[-1]  # 两组计数在同一段脚本里


def test_profile_is_unknown_on_probe_failure() -> None:
    """探测抛错、命令失败或计数非法时都退回未知规模，避免误判。"""
    assert profile_workspace(_Sandbox(raises=True), "/ws") == RepoProfile()  # type: ignore[arg-type]
    assert profile_workspace(_Sandbox(ok=False), "/ws") == RepoProfile()  # type: ignore[arg-type]
    assert (
        profile_workspace(_Sandbox({"total": "nonsense"}), "/ws")  # type: ignore[arg-type]
        == RepoProfile()
    )


def test_small_repo_disables_delegation() -> None:
    """小仓库不允许委派，最大次数为 0。"""
    policy = delegation_policy(RepoProfile(file_count=10), _settings())
    assert policy.allowed is False
    assert policy.max_calls == 0


def test_medium_repo_caps_delegation_at_two() -> None:
    """中等仓库最多委派 2 次。"""
    policy = delegation_policy(RepoProfile(file_count=50), _settings())
    assert policy.allowed is True
    assert policy.max_calls == 2


def test_large_repo_caps_delegation_at_four() -> None:
    """大仓库最多委派 4 次。"""
    policy = delegation_policy(RepoProfile(file_count=150), _settings())
    assert policy.allowed is True
    assert policy.max_calls == 4


def test_very_large_repo_uses_the_configured_maximum() -> None:
    """超大仓库用配置的最大次数（默认 6）。"""
    policy = delegation_policy(RepoProfile(file_count=500), _settings())
    assert policy.allowed is True
    assert policy.max_calls == 6


def test_unknown_size_stays_enabled_to_avoid_false_negatives() -> None:
    """探测失败（规模未知）时保守放行，避免误伤。"""
    policy = delegation_policy(RepoProfile(), _settings())
    assert policy.allowed is True
    assert policy.max_calls == 6


def test_explore_disabled_wins_over_size() -> None:
    """即使仓库很大，explore 关闭时也不允许委派。"""
    policy = delegation_policy(
        RepoProfile(file_count=500), _settings(explore_enabled=False)
    )
    assert policy.allowed is False
    assert policy.max_calls == 0


def test_should_orchestrate_requires_a_known_large_repo() -> None:
    """规模未知或太小都不进编排；达到阈值才启用。"""
    assert should_orchestrate("重构认证流程", RepoProfile(), _settings()) is False
    assert (
        should_orchestrate(
            "重构认证流程", RepoProfile(file_count=10), _settings()
        )
        is False
    )
    assert (
        should_orchestrate(
            "重构认证流程", RepoProfile(file_count=50), _settings()
        )
        is True
    )


def test_should_orchestrate_prefers_direct_for_a_single_file() -> None:
    """单文件任务即使大仓库也走 direct；多文件/多交付物才进编排。"""
    profile = RepoProfile(file_count=50)

    assert should_orchestrate("在 app/alpha.py 实现折扣逻辑", profile, _settings()) is False
    # 两个文件 + 多交付物信号：仍交给编排。
    assert (
        should_orchestrate(
            "同时修改 app/alpha.py 和 app/beta.py", profile, _settings()
        )
        is True
    )


def test_should_orchestrate_handles_readonly_and_small_edits() -> None:
    """只读问答与小改动不进编排；带写动作但仍是单工作线时走 direct。"""
    profile = RepoProfile(file_count=50)

    assert should_orchestrate("解释 app/main.py 的启动流程", profile, _settings()) is False
    assert should_orchestrate("修一下 README 的 typo", profile, _settings()) is False
    # 带写动作的"怎么..."不是只读问答；但单工作线仍走 direct，
    # 只有多交付物信号才进编排。
    assert should_orchestrate("怎么实现登录重试", profile, _settings()) is False
    assert (
        should_orchestrate(
            "同时实现登录重试和审计日志", profile, _settings()
        )
        is True
    )


def test_parallel_width_prior_distinguishes_serial_and_multi() -> None:
    """串行任务预估宽度为 1；多交付物/多路径/编号列表预估 ≥2。"""
    profile = RepoProfile(file_count=50)

    assert estimate_parallel_width("修复登录失败", profile) == 1
    assert estimate_parallel_width("重构认证流程", profile) >= 2
    assert (
        estimate_parallel_width(
            "同时实现登录重试和审计日志", profile
        )
        >= 2
    )
    assert (
        estimate_parallel_width(
            "修改 app/a.py、app/b.py 和 pkg/c.py", profile
        )
        >= 2
    )
    assert (
        estimate_parallel_width(
            "1. 加折扣\n2. 补测试\n3. 更新文档", profile
        )
        >= 2
    )


def test_should_orchestrate_honors_scenario_min_files() -> None:
    """场景可覆盖触发编排的最小文件数：默认不触发、调低后触发。"""
    profile = RepoProfile(file_count=10)
    request = "同时改 app/a.py 和 app/b.py"

    assert should_orchestrate(request, profile, _settings()) is False
    assert (
        should_orchestrate(request, profile, _settings(), min_files=5) is True
    )


def test_should_orchestrate_can_be_disabled() -> None:
    """关闭智能入口后，满足规模的任务也直接编排（不再做单文件降级判断）。"""
    profile = RepoProfile(file_count=50)
    settings = _settings(orchestrator_smart_entry=False)

    assert should_orchestrate("在 app/alpha.py 实现折扣", profile, settings) is True
