"""场景画像（RFC-0013）。

场景只影响路径建议、预算与提示模块；**不扩大工具权限**。
P0 只做确定性解析与观测，默认行为等价于改动前。
"""

from ubismart.scenarios.registry import (
    BUILTIN_PROFILES,
    ScenarioConfigError,
    get_profile,
    load_overrides,
    profile_ids,
)
from ubismart.scenarios.resolver import ScenarioDecision, resolve_scenario
from ubismart.scenarios.types import (
    EXPLICIT_AUTO,
    GENERAL_SCENARIO,
    SCENARIO_SOURCES,
    ScenarioProfile,
)

__all__ = [
    "BUILTIN_PROFILES",
    "EXPLICIT_AUTO",
    "GENERAL_SCENARIO",
    "SCENARIO_SOURCES",
    "ScenarioConfigError",
    "ScenarioDecision",
    "ScenarioProfile",
    "get_profile",
    "load_overrides",
    "profile_ids",
    "resolve_scenario",
]
