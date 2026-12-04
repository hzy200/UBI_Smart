"""安全 profile 的强制覆盖与读保护。"""

from __future__ import annotations

import hashlib

import pytest

from ubismart.config import Settings, apply_security_profile
from ubismart.memory.longterm import resolve_memory_root
from ubismart.sandbox.policy import CommandLevel, classify
from ubismart.security.read_policy import (
    is_protected_read_path,
    protected_read_reason,
)


class _HomeSandbox:
    """只需提供固定 home 路径的沙箱桩，用于记忆根解析。"""

    def home(self) -> str:
        """返回固定 home 路径。"""
        return "/home/tester"


def test_untrusted_profile_forces_hard_controls() -> None:
    """untrusted profile 会强制覆盖用户配置的沙箱/网络/审批/信任项。"""
    raw = Settings(
        _env_file=None,
        security_profile="untrusted",
        shell_sandbox="off",
        shell_network=True,
        approval_mode="approve",
        trust_repo_instructions=True,
        trust_repo_memory=True,
        allow_rules="shell_exec:*",
    )

    settings = apply_security_profile(raw)

    assert settings.shell_sandbox == "bwrap"
    assert settings.shell_network is False
    assert settings.approval_mode == "ask"
    assert settings.trust_repo_instructions is False
    assert settings.trust_repo_memory is False
    assert settings.allow_rules == ""
    assert settings.audit_enabled is True


def test_production_profile_is_read_only_and_offline() -> None:
    """production profile 强制离线、deny 审批，并清空 allow_rules。"""
    raw = Settings(
        _env_file=None,
        security_profile="production",
        shell_sandbox="off",
        shell_network=True,
        approval_mode="approve",
        trust_repo_instructions=True,
        trust_repo_memory=True,
        allow_rules="shell_exec:*",
    )

    settings = apply_security_profile(raw)

    assert settings.shell_sandbox == "bwrap"
    assert settings.shell_network is False
    assert settings.approval_mode == "deny"
    assert settings.allow_rules == ""
    assert settings.trust_repo_instructions is False
    assert settings.trust_repo_memory is False


def test_production_profile_forces_runtime_read_only(tmp_path) -> None:
    """即使构造时显式允许写入，production 下运行时仍被强制只读。"""
    from ubismart.audit import AuditLogger
    from ubismart.runtime import AgentRuntime

    settings = Settings(
        _env_file=None,
        security_profile="production",
        audit_dir=str(tmp_path),
        wsl_workspace="/ws",
    )
    runtime = AgentRuntime(
        settings,
        workspace="/ws",
        allow_write=True,
        approval_mode="approve",
        audit=AuditLogger(tmp_path),
    )

    assert runtime.allow_write is False
    assert runtime.policy.approval_mode == "deny"
    assert runtime.policy.allow_write is False


def test_local_profile_is_unchanged() -> None:
    """local profile 是默认值：返回同一对象，不做任何覆盖。"""
    raw = Settings(
        _env_file=None,
        security_profile="local",
        shell_sandbox="off",
        approval_mode="approve",
        trust_repo_instructions=True,
    )

    assert apply_security_profile(raw) is raw


def test_protected_read_paths_and_templates() -> None:
    """常见凭据文件禁止读取，模板文件放行。"""
    assert protected_read_reason(".env")
    assert protected_read_reason("config/.env")
    assert protected_read_reason(".ssh/id_rsa")
    assert protected_read_reason("certs/server.pem")
    assert protected_read_reason(".env.example") is None
    assert protected_read_reason("src/app.py") is None
    assert is_protected_read_path("id_ed25519")
    # 新增的常见凭据文件
    assert is_protected_read_path(".npmrc")
    assert is_protected_read_path(".netrc")
    assert is_protected_read_path(".aws/credentials")
    assert is_protected_read_path("config/.aws/credentials")
    assert is_protected_read_path(".kube/config")
    assert is_protected_read_path("deploy/credentials.json")
    assert is_protected_read_path("infra/prod.tfstate")
    assert is_protected_read_path("keys/service-account.json")


def test_shell_reads_of_secret_files_are_escalated() -> None:
    """shell 读敏感文件（含 glob 与配置追加的规则）被提升到 MUTATE 及以上。"""
    assert classify("cat .env").level >= CommandLevel.MUTATE
    assert classify("head -n 5 config/.env.local").level >= CommandLevel.MUTATE
    assert classify("cat .env.example").level == CommandLevel.READ
    # shell 展开前的 glob 形状
    assert classify("cat .env*").level >= CommandLevel.MUTATE
    assert classify("cat *.key").level >= CommandLevel.MUTATE
    # 用配置追加的 glob 也要在 shell 路径生效
    assert (
        classify("cat config/prod.toml").level == CommandLevel.READ
    )
    assert (
        classify(
            "cat config/prod.toml", read_deny_globs="config/prod.toml"
        ).level
        >= CommandLevel.MUTATE
    )


def test_environment_dump_and_secret_searches_require_confirmation() -> None:
    """环境变量转储与疑似命中密钥的检索按 L3 处理，需用户确认。"""
    assert classify("printenv").level is CommandLevel.DANGER
    assert classify("env").level is CommandLevel.DANGER
    # 疑似命中秘密文件的检索按 L3：`approve` 模式会自动放行 L2，自动放行等于
    # 把凭据直接读进上下文。
    assert classify("grep -rn password src/").level is CommandLevel.DANGER
    assert classify("rg -n api_key .").level is CommandLevel.DANGER
    # 不含秘密词的普通检索仍然是 L0
    assert classify("grep -rn todo src/").level is CommandLevel.READ


def test_memory_root_moves_outside_untrusted_workspace() -> None:
    """不可信仓库的记忆根迁到 home 下的哈希目录，避免被仓库内容污染。"""
    trusted = Settings(_env_file=None, trust_repo_memory=True)
    untrusted = Settings(_env_file=None, trust_repo_memory=False, memory_root="")
    explicit = Settings(
        _env_file=None,
        trust_repo_memory=False,
        memory_root="/var/lib/memory",
    )

    assert resolve_memory_root(trusted, _HomeSandbox(), "/repo") == "/repo"
    digest = hashlib.sha1(b"/repo").hexdigest()[:12]
    assert (
        resolve_memory_root(untrusted, _HomeSandbox(), "/repo")
        == f"/home/tester/.agent-memory/{digest}"
    )
    other = hashlib.sha1(b"/other").hexdigest()[:12]
    assert (
        resolve_memory_root(untrusted, _HomeSandbox(), "/other")
        == f"/home/tester/.agent-memory/{other}"
    )
    assert resolve_memory_root(explicit, _HomeSandbox(), "/repo") == "/var/lib/memory"


def test_unknown_security_profile_fails_closed() -> None:
    """拼错/未知的 profile 名不能静默当 local，必须报错。"""
    raw = Settings(_env_file=None, security_profile="prod")
    with pytest.raises(ValueError, match="未知的 AGENT_SECURITY_PROFILE"):
        apply_security_profile(raw)


def test_nonlocal_profile_result_is_explicitly_enforced() -> None:
    """所有非 local profile 都显式落成 bwrap 沙箱 + 断网。"""
    for profile in ("untrusted", "production", "ops"):
        raw = Settings(
            _env_file=None,
            security_profile=profile,
            shell_sandbox="off",
            shell_network=True,
        )
        settings = apply_security_profile(raw)
        assert settings.shell_sandbox == "bwrap"
        assert settings.shell_network is False
