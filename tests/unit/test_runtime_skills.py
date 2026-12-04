"""运行期技能索引：开关与内置技能注入。"""

from __future__ import annotations

from ubismart.config import Settings
from ubismart.runtime import AgentRuntime


def _settings(**overrides) -> Settings:
    """构造带测试默认值的 Settings，允许覆盖开关。"""
    return Settings(
        _env_file=None,
        deepseek_api_key="sk-test",
        wsl_workspace="/ws",
        **overrides,
    )


def test_skill_index_is_empty_when_disabled() -> None:
    """关闭技能时索引为空。"""
    runtime = AgentRuntime(
        _settings(skills_enabled=False), workspace="/ws"
    )
    assert runtime._load_skills_index("代码审查") == ""


def test_skill_index_includes_builtin_skills() -> None:
    """开启技能且无外部仓库时，索引仍包含内置的 code-review。"""
    runtime = AgentRuntime(
        _settings(skills_enabled=True, skills_repo=""),
        workspace="/ws",
    )
    text = runtime._load_skills_index("代码审查")
    assert "code-review" in text
