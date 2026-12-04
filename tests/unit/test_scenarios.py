"""场景画像的确定性解析与覆盖文件校验（RFC-0013 / ADR-0044）。

这些测试不需要 WSL、模型或工作区：resolver 是纯函数，覆盖文件用 tmp_path。
"""

from __future__ import annotations

import json

import pytest

from ubismart.llm.prompts import compose_system_prompt, scenario_prompt_for
from ubismart.scenarios import (
    BUILTIN_PROFILES,
    ScenarioConfigError,
    load_overrides,
    resolve_scenario,
)


def test_default_is_general_fallback() -> None:
    """无明确信号时退回 general，来源 fallback、置信度为 0。"""
    decision = resolve_scenario("把这个函数改快一点")

    assert decision.profile_id == "general"
    assert decision.source == "fallback"
    assert decision.confidence == 0.0
    assert decision.signals == ()


def test_explicit_profile_wins() -> None:
    """显式指定的画像优先于规则推断，来源记为 user。"""
    decision = resolve_scenario(
        "任意请求", requested="enterprise", file_count=5
    )

    assert decision.profile_id == "enterprise"
    assert decision.source == "user"
    assert decision.confidence == 1.0


def test_unknown_explicit_profile_falls_back() -> None:
    """显式画像名不存在时回退 general，但记录请求值与错误原因。"""
    decision = resolve_scenario("任意请求", requested="not-a-scenario")

    assert decision.profile_id == "general"
    assert decision.source == "invalid"
    assert decision.requested == "not-a-scenario"
    assert "unknown scenario profile" in decision.error


def test_rule_strong_hints_select_profile() -> None:
    """强规则命中（如“论文”）时直接选中 research，并记录命中的信号。"""
    decision = resolve_scenario("读一下这篇论文，提炼实验结论")

    assert decision.profile_id == "research"
    assert decision.source == "rule"
    assert "论文" in decision.signals


def test_weak_signal_falls_back_to_general() -> None:
    """只有弱信号时不足以切换画像，仍退回 general。"""
    decision = resolve_scenario("这个服务怎么用")

    assert decision.profile_id == "general"
    assert decision.source == "fallback"


def test_file_count_constraint_keeps_enterprise_out_of_small_repo() -> None:
    """企业画像要求最小文件数，小仓即便命中关键词也不选中。"""
    small = resolve_scenario("微服务 数据库迁移", file_count=5)
    large = resolve_scenario("微服务 数据库迁移", file_count=50)

    assert small.profile_id == "general"
    assert large.profile_id == "enterprise"


def test_script_profile_respects_max_files() -> None:
    """脚本画像有文件数上限，超过的大仓不再套用 script 画像。"""
    small = resolve_scenario("写个脚本，转一下 CSV", file_count=3)
    large = resolve_scenario("写个脚本，转一下 CSV", file_count=120)

    assert small.profile_id == "script"
    assert large.profile_id == "general"


def test_network_lab_is_never_auto_selected() -> None:
    """network_lab 只允许显式选择，规则命中也要记 explicit-only 并回退。"""
    decision = resolve_scenario("做一次网络实验，抓包看看端口")

    assert decision.profile_id == "general"
    assert decision.source == "fallback"
    assert "network_lab:explicit-only" in decision.signals


def test_network_lab_can_be_selected_explicitly() -> None:
    """显式请求 network_lab 时正常选中，来源为 user。"""
    decision = resolve_scenario("做一次网络实验", requested="network_lab")

    assert decision.profile_id == "network_lab"
    assert decision.source == "user"


def test_resolution_is_deterministic() -> None:
    """相同输入得到完全相同的解析结果，便于复现。"""
    first = resolve_scenario("微服务 数据库迁移", file_count=50)
    second = resolve_scenario("微服务 数据库迁移", file_count=50)

    assert first == second


def test_overrides_can_change_thresholds(tmp_path) -> None:
    """覆盖配置可调整阈值，未覆盖字段仍沿用内置默认值。"""
    path = tmp_path / "scenarios.json"
    path.write_text(
        json.dumps({"profiles": {"enterprise": {"min_files": 5}}}),
        encoding="utf-8",
    )

    overrides = load_overrides(path)

    assert overrides["enterprise"].min_files == 5
    assert overrides["enterprise"].display_name == BUILTIN_PROFILES["enterprise"].display_name
    decision = resolve_scenario(
        "微服务 数据库迁移", file_count=5, overrides=overrides
    )
    assert decision.profile_id == "enterprise"


def test_overrides_reject_unknown_profile(tmp_path) -> None:
    """覆盖配置不允许新增场景画像。"""
    path = tmp_path / "scenarios.json"
    path.write_text(
        json.dumps({"profiles": {"enterprisex": {"min_files": 5}}}),
        encoding="utf-8",
    )

    with pytest.raises(ScenarioConfigError, match="不允许新增场景"):
        load_overrides(path)


def test_overrides_reject_unknown_field(tmp_path) -> None:
    """覆盖配置只允许已知字段，未知字段（如工具白名单）被拒。"""
    path = tmp_path / "scenarios.json"
    path.write_text(
        json.dumps({"profiles": {"enterprise": {"tool_allowlist": ["rm"]}}}),
        encoding="utf-8",
    )

    with pytest.raises(ScenarioConfigError, match="未知字段"):
        load_overrides(path)


def test_overrides_cannot_weaken_explicit_only_safety(tmp_path) -> None:
    """`requires_explicit` 等安全字段不可被覆盖削弱，尝试即按未知字段拒绝。"""
    path = tmp_path / "scenarios.json"
    path.write_text(
        json.dumps({"profiles": {"network_lab": {"requires_explicit": False}}}),
        encoding="utf-8",
    )

    with pytest.raises(ScenarioConfigError, match="未知字段"):
        load_overrides(path)


def test_overrides_reject_bad_json(tmp_path) -> None:
    """覆盖文件不是合法 JSON 时报出明确错误。"""
    path = tmp_path / "scenarios.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(ScenarioConfigError, match="不是合法 JSON"):
        load_overrides(path)


def test_scenario_prompt_exists_for_specialized_profiles() -> None:
    """专业画像有专属提示词，general 与未知画像返回空串。"""
    assert "科研" in scenario_prompt_for("research")
    assert "企业" in scenario_prompt_for("enterprise")
    assert scenario_prompt_for("general") == ""
    assert scenario_prompt_for("unknown") == ""


def test_scenario_prompt_is_placed_after_project_instructions() -> None:
    """拼装顺序：项目指令 > 场景提示 > 技能索引，层级不能倒置。"""
    prompt = compose_system_prompt(
        project_instructions="PROJECT_RULES",
        scenario_prompt="SCENARIO_RULES",
        skills_index="SKILLS_INDEX",
    )

    assert prompt.index("PROJECT_RULES") < prompt.index("SCENARIO_RULES")
    assert prompt.index("SCENARIO_RULES") < prompt.index("SKILLS_INDEX")
