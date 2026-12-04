"""场景画像的数据契约。

profile 是**数据**，不是代码分支：字段只描述路径偏好、预算与提示模块，
不允许携带工具白名单或绕过审批的开关。新增字段前先问：它会不会让模型
获得更多权限？如果是，就不属于这里。
"""

from __future__ import annotations

from dataclasses import dataclass

GENERAL_SCENARIO = "general"
EXPLICIT_AUTO = "auto"
# 解析来源：user（显式）/ rule（确定性信号）/ fallback（未命中）/ invalid（非法值）
SCENARIO_SOURCES = frozenset({"user", "rule", "fallback", "invalid"})


@dataclass(frozen=True, slots=True)
class ScenarioProfile:
    """一个场景的只读描述。

    `requires_explicit=True` 的 profile（目前只有 network_lab）规则层永不自动
    选择 —— 它涉及网络策略，必须由用户显式承担。
    """

    id: str
    display_name: str
    description: str = ""
    # 强信号命中一次即可参与选择；弱信号只用于加权，不单独定案。
    strong_hints: tuple[str, ...] = ()
    weak_hints: tuple[str, ...] = ()
    # 0 表示不限制。文件数未知（0）时两条约束都不生效。
    min_files: int = 0
    max_files: int = 0
    # 仅作为建议值；最终工作流仍受写权限、仓库规模与编排开关约束。
    default_workflow: str = "direct"
    allowed_workflows: tuple[str, ...] = ("direct",)
    prompt_module: str = ""
    eval_suites: tuple[str, ...] = ()
    requires_explicit: bool = False
