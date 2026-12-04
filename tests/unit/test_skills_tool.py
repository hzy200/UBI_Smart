"""skill_read：L0 只读、按需读取与可用性开关。"""

from __future__ import annotations

import json

from ubismart.config import Settings
from ubismart.graph.nodes.approve import tool_level
from ubismart.sandbox.policy import CommandLevel
from ubismart.tools.artifacts import unpack
from ubismart.tools.registry import build_tools
from ubismart.tools.skills import SKILL_READ_TOOL, build_skill_tools


def _settings(**overrides) -> Settings:
    """构造指向测试工作区的配置。"""
    return Settings(
        _env_file=None,
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
        **overrides,
    )


def test_skill_read_is_registered_as_l0() -> None:
    """skill_read 属于 L0 只读：读取技能正文不产生副作用，可自动执行。"""
    assert tool_level(SKILL_READ_TOOL, {}) is CommandLevel.READ


def test_skill_read_is_only_built_when_enabled() -> None:
    """技能功能关闭时不出现在工具组里；开启即注册。"""
    disabled = _settings(skills_enabled=False)
    assert SKILL_READ_TOOL not in [
        tool.name
        for tool in build_tools(
            disabled, groups=frozenset({"skills"})
        )
    ]

    enabled = _settings(skills_enabled=True, skills_repo="")
    assert SKILL_READ_TOOL in [
        tool.name
        for tool in build_tools(
            enabled, groups=frozenset({"skills"})
        )
    ]


def test_skill_read_returns_builtin_body_and_reports_unknown() -> None:
    """已知内置技能返回正文且 ok=True；未知技能返回「技能不可用」且 ok=False。"""
    tools = build_skill_tools(
        _settings(skills_enabled=True, skills_repo="")
    )
    tool = next(item for item in tools if item.name == SKILL_READ_TOOL)

    raw = tool.invoke(
        {"name": "code-review", "resource": "", "reason": "review"}
    )
    text, artifact = unpack(raw)
    assert "代码审查流程" in text
    assert artifact["ok"] is True

    raw = tool.invoke({"name": "does-not-exist"})
    text, artifact = unpack(raw)
    assert "技能不可用" in text
    assert artifact["ok"] is False
    json.dumps(artifact)  # 产物必须可序列化
