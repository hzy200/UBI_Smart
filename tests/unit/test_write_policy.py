"""文件写入的内容级保护。"""

from __future__ import annotations

from ubismart.security.write_policy import protected_write_reason


def test_env_and_keys_are_protected() -> None:
    """`.env`、私钥与 `.ssh` 配置等敏感文件不得被写入。"""
    assert protected_write_reason(".env")
    assert protected_write_reason("config/prod.key")
    assert protected_write_reason("id_rsa")
    assert protected_write_reason(".ssh/config")


def test_env_templates_are_allowed() -> None:
    """模板文件（example/sample/template）不含真实密钥，允许写入。"""
    assert protected_write_reason(".env.example") is None
    assert protected_write_reason(".env.sample") is None
    assert protected_write_reason(".env.template") is None


def test_git_internal_and_agent_state_are_protected() -> None:
    """`.git` 内部与 agent 自己的状态目录同样受保护，防止被改写。"""
    assert protected_write_reason(".git/config")
    assert protected_write_reason(".agent/backups/x")


def test_normal_source_file_is_allowed() -> None:
    """普通源码文件不在保护范围内。"""
    assert protected_write_reason("app/main.py") is None


def test_extra_globs_extend_the_defaults() -> None:
    """额外的 glob 是在默认规则之上追加，而非替换默认规则。"""
    assert protected_write_reason("docs/generated.md") is None
    assert (
        protected_write_reason(
            "docs/generated.md", extra_globs="docs/generated.md"
        )
        is not None
    )
