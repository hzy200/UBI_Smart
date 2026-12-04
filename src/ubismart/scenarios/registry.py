"""内置场景 profile 与可选覆盖文件。

覆盖文件只允许修改内置 profile 的字段，**不允许新增 id**：拼写错误不应制造
一个隐形的“新场景”。解析失败由调用方回退 general，而不是继续读半个文件。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

from ubismart.scenarios.types import GENERAL_SCENARIO, ScenarioProfile


class ScenarioConfigError(ValueError):
    """覆盖文件不可用；调用方应回退 general 并留痕。"""


# 内置 profile 的唯一来源；覆盖文件只能就地改字段，不能在这里之外新增 id。
BUILTIN_PROFILES: dict[str, ScenarioProfile] = {
    GENERAL_SCENARIO: ScenarioProfile(
        id=GENERAL_SCENARIO,
        display_name="通用",
        description="未命中任何场景时的兜底；路径与预算保持现状。",
        default_workflow="direct",
        allowed_workflows=(
            "direct",
            "parallel_readonly",
            "orchestrated_implement",
            "document_pipeline",
            "architecture_change",
        ),
    ),
    "research": ScenarioProfile(
        id="research",
        display_name="科研实验与论文阅读",
        description="文档/论文阅读、证据提炼与报告撰写；不代跑实验。",
        strong_hints=("pdf", "论文", "文献", "综述", "arxiv", "paper"),
        weak_hints=("报告", "提炼", "总结", "归纳", "实验数据", "引用"),
        default_workflow="document_pipeline",
        allowed_workflows=("direct", "parallel_readonly", "document_pipeline"),
        prompt_module="research",
        eval_suites=("papers", "document"),
    ),
    "enterprise": ScenarioProfile(
        id="enterprise",
        display_name="企业级应用开发",
        description="多模块/多交付物、接口优先与分阶段写；验证需宿主可控。",
        strong_hints=(
            "微服务", "monorepo", "数据库迁移", "迁移脚本", "多服务", "服务端", "企业级"
        ),
        weak_hints=(
            "服务", "接口", "数据库", "部署", "租户", "权限",
            "api", "migration", "deploy", "schema",
        ),
        min_files=30,
        default_workflow="orchestrated_implement",
        allowed_workflows=(
            "direct",
            "parallel_readonly",
            "orchestrated_implement",
            "architecture_change",
        ),
        prompt_module="enterprise",
        eval_suites=("enterprise",),
    ),
    "legacy": ScenarioProfile(
        id="legacy",
        display_name="系统级遗留改造",
        description="旧代码/多语言混合；先影响分析，再保守修改与回归。",
        strong_hints=("遗留系统", "旧系统", "历史代码", "老代码", "祖传代码", "legacy"),
        weak_hints=("重构", "迁移", "兼容", "回归", "升级"),
        min_files=30,
        default_workflow="orchestrated_implement",
        allowed_workflows=(
            "direct",
            "parallel_readonly",
            "orchestrated_implement",
            "architecture_change",
        ),
        prompt_module="legacy",
        eval_suites=("legacy",),
    ),
    "industrial": ScenarioProfile(
        id="industrial",
        display_name="工业与嵌入式开发",
        description="确定性构建、离线优先与强审计；不宣称内核级实时隔离。",
        strong_hints=(
            "plc", "嵌入式", "固件", "工业控制", "交叉编译",
            "modbus", "can总线", "实时系统", "工控",
        ),
        weak_hints=("工业", "设备", "传感器", "产线", "rtos"),
        default_workflow="direct",
        allowed_workflows=("direct", "parallel_readonly", "orchestrated_implement"),
        prompt_module="industrial",
        eval_suites=("industrial",),
    ),
    "script": ScenarioProfile(
        id="script",
        display_name="轻量脚本与插件",
        description="小目录、单文件或一次性工具；减少探索与编排固定成本。",
        strong_hints=(
            "写个脚本", "写一个脚本", "命令行工具", "小工具",
            "bash脚本", "shell脚本", "自动化脚本",
        ),
        weak_hints=("脚本", "cli", "plugin", "插件", "一次性"),
        max_files=29,
        default_workflow="direct",
        allowed_workflows=("direct",),
        prompt_module="script",
        eval_suites=("script",),
    ),
    "testing": ScenarioProfile(
        id="testing",
        display_name="软件测试与回归",
        description="以测试/覆盖率为目标；验证与失败定位优先。",
        strong_hints=(
            "单元测试", "回归测试", "测试用例", "覆盖率",
            "pytest", "unittest", "jest", "vitest",
        ),
        weak_hints=("测试", "用例", "断言", "mock"),
        default_workflow="direct",
        allowed_workflows=("direct", "parallel_readonly"),
        prompt_module="testing",
        eval_suites=("testing",),
    ),
    "network_lab": ScenarioProfile(
        id="network_lab",
        display_name="网络实验（显式）",
        description="受控私网/抓包实验；必须显式选择，规则层永不自动命中。",
        strong_hints=(
            "网络实验", "抓包", "端口扫描", "路由实验",
            "防火墙规则", "netns", "tcpdump", "wireshark",
        ),
        weak_hints=("网络", "iptables", "tcp", "udp", "dns", "路由", "nat"),
        default_workflow="direct",
        allowed_workflows=("direct",),
        prompt_module="network_lab",
        eval_suites=("network",),
        requires_explicit=True,
    ),
}

# 这三项是安全属性，不允许被覆盖文件改动：改 id 等于新增场景，
# 改 requires_explicit 会让网络实验可被规则命中，改白名单等于扩大权限。
_NON_OVERRIDABLE = frozenset({"id", "requires_explicit", "allowed_workflows"})
_OVERRIDABLE_FIELDS = frozenset(
    field.name for field in fields(ScenarioProfile)
    if field.name not in _NON_OVERRIDABLE
)
_TUPLE_FIELDS = frozenset({"strong_hints", "weak_hints", "eval_suites"})
_INT_FIELDS = frozenset({"min_files", "max_files"})
_STR_FIELDS = frozenset(
    {"display_name", "description", "default_workflow", "prompt_module"}
)


def profile_ids() -> tuple[str, ...]:
    """返回全部内置场景 id（排序后），供文档/契约生成使用。"""
    return tuple(sorted(BUILTIN_PROFILES))


def get_profile(profile_id: str) -> ScenarioProfile | None:
    """按 id（忽略大小写与空白）取内置 profile；未知返回 ``None``。"""
    return BUILTIN_PROFILES.get(str(profile_id or "").strip().lower())


def _read_override_map(target: Path) -> Mapping[str, Any]:
    """读取覆盖文件并取出 profile 映射，统一把各类读取/解析错误包成
    ``ScenarioConfigError``，让调用方能一致地回退 general。
    """
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ScenarioConfigError(f"场景覆盖文件不存在：{target}") from exc
    except OSError as exc:
        raise ScenarioConfigError(f"场景覆盖文件不可读：{target}") from exc
    except json.JSONDecodeError as exc:
        raise ScenarioConfigError(f"场景覆盖文件不是合法 JSON：{target}") from exc
    if not isinstance(payload, dict):
        raise ScenarioConfigError("场景覆盖文件顶层必须是对象")
    data = payload.get("profiles", payload)
    if not isinstance(data, dict):
        raise ScenarioConfigError("profiles 必须是对象")
    return data


def load_overrides(path: str | Path | None) -> dict[str, ScenarioProfile]:
    """读取可选 JSON 覆盖文件。

    形状：``{"profiles": {"enterprise": {"min_files": 20}}}``；也接受顶层直接
    是 profile 字典。只覆盖内置 id，未知 id/字段一律报错。
    """
    if not path or not str(path).strip():
        return {}
    data = _read_override_map(Path(str(path)))
    overrides: dict[str, ScenarioProfile] = {}
    for raw_id, patch in data.items():
        profile_id = str(raw_id or "").strip().lower()
        base = BUILTIN_PROFILES.get(profile_id)
        if base is None:
            raise ScenarioConfigError(f"覆盖文件不允许新增场景：{profile_id}")
        if not isinstance(patch, dict):
            raise ScenarioConfigError(f"场景 {profile_id} 的覆盖值必须是对象")
        unknown = set(patch) - _OVERRIDABLE_FIELDS
        if unknown:
            raise ScenarioConfigError(
                f"场景 {profile_id} 含未知字段：{', '.join(sorted(unknown))}"
            )
        overrides[profile_id] = replace(base, **_coerce_patch(profile_id, patch))
    return overrides


def _coerce_patch(profile_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
    """按字段类型校验并转换覆盖值；类型不符立即报错，不做隐式转换。"""
    out: dict[str, Any] = {}
    for key, value in patch.items():
        if key in _TUPLE_FIELDS:
            if isinstance(value, str):
                out[key] = (value,)
            elif isinstance(value, (list, tuple)):
                out[key] = tuple(str(item) for item in value)
            else:
                raise ScenarioConfigError(f"{profile_id}.{key} 必须是字符串数组")
        elif key in _INT_FIELDS:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ScenarioConfigError(f"{profile_id}.{key} 必须是非负整数")
            out[key] = value
        elif key in _STR_FIELDS:
            if not isinstance(value, str):
                raise ScenarioConfigError(f"{profile_id}.{key} 必须是字符串")
            out[key] = value
        else:  # pragma: no cover - 由 unknown 检查兜底
            raise ScenarioConfigError(f"{profile_id}.{key} 不可覆盖")
    return out
