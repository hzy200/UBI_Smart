"""确定性场景解析。

顺序固定：显式指定 > 规则信号 > fallback general。解析器不调模型、不读工作区，
输入只有请求文本、文件数与可选的覆盖 profile，因此同一输入必然得到同一结果。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from ubismart.scenarios.registry import BUILTIN_PROFILES
from ubismart.scenarios.types import (
    EXPLICIT_AUTO,
    GENERAL_SCENARIO,
    ScenarioProfile,
)

_NETWORK_MARKER = "network_lab:explicit-only"


@dataclass(frozen=True, slots=True)
class ScenarioDecision:
    """一次场景解析的结果。

    ``source`` 取值见 ``SCENARIO_SOURCES``；``error`` 只在显式值非法时带信息，
    调用方据此留痕，但仍应以 ``profile`` 为准继续运行（不中断、不扩权）。
    """

    profile: ScenarioProfile
    source: str
    confidence: float = 0.0
    signals: tuple[str, ...] = ()
    requested: str = EXPLICIT_AUTO
    error: str = ""

    @property
    def profile_id(self) -> str:
        """便捷取 profile 的 id。"""
        return self.profile.id


def resolve_scenario(
    request: str,
    *,
    file_count: int = 0,
    requested: str = EXPLICIT_AUTO,
    overrides: Mapping[str, ScenarioProfile] | None = None,
) -> ScenarioDecision:
    """解析本次 run 的场景。

    - 非法/未知的显式值 → general + source=invalid（不中断、不扩大权限）；
    - 弱信号不足以单独定案；强信号与文件数约束共同决定；
    - ``requires_explicit`` 的 profile 永不自动选择。
    """
    profiles = _profiles(overrides)
    general = profiles[GENERAL_SCENARIO]

    explicit = str(requested or EXPLICIT_AUTO).strip().lower() or EXPLICIT_AUTO
    if explicit != EXPLICIT_AUTO:
        profile = profiles.get(explicit)
        if profile is not None:
            return ScenarioDecision(
                profile=profile,
                source="user",
                confidence=1.0,
                requested=explicit,
            )
        return ScenarioDecision(
            profile=general,
            source="invalid",
            confidence=0.0,
            requested=explicit,
            error=f"unknown scenario profile: {explicit}",
        )

    best, best_key, best_signals, network_hits = _best_rule_match(
        profiles, str(request or "").lower(), file_count
    )
    if best is None:
        signals = (
            tuple(dict.fromkeys((*network_hits, *_NETWORK_MARKER_TUPLE)))
            if network_hits
            else ()
        )
        return ScenarioDecision(
            profile=general,
            source="fallback",
            confidence=0.0,
            signals=signals,
            requested=EXPLICIT_AUTO,
        )
    confidence = min(1.0, 0.5 + 0.1 * float(best_key[0]))
    signals = best_signals
    if network_hits:
        signals = tuple(dict.fromkeys((*signals, *_NETWORK_MARKER_TUPLE)))
    return ScenarioDecision(
        profile=best,
        source="rule",
        confidence=round(confidence, 3),
        signals=signals,
        requested=EXPLICIT_AUTO,
    )


def _best_rule_match(
    profiles: dict[str, ScenarioProfile],
    text: str,
    file_count: int,
) -> tuple[
    ScenarioProfile | None,
    tuple[int, int, str] | None,
    tuple[str, ...],
    tuple[str, ...],
]:
    """在规则层挑得分最高的 profile。

    强信号权重 2、弱信号权重 1；无强信号时要求总分至少 3 才定案。文件数
    作为规模约束先过滤。``requires_explicit`` 的 profile 只把命中收集进
    ``network_hits`` 供留痕，绝不参与选择。
    """
    best: ScenarioProfile | None = None
    best_key: tuple[int, int, str] | None = None
    best_signals: tuple[str, ...] = ()
    network_hits: tuple[str, ...] = ()
    for profile in sorted(profiles.values(), key=lambda item: item.id):
        if profile.id == GENERAL_SCENARIO or profile.requires_explicit:
            hits = _hits(profile, text)
            if profile.requires_explicit and hits:
                network_hits = tuple(f"{profile.id}:{hit}" for hit in hits)
            continue
        if not _file_count_allows(profile, file_count):
            continue
        strong = tuple(hit for hit in profile.strong_hints if hit and hit in text)
        weak = tuple(
            hit
            for hit in profile.weak_hints
            if hit and hit in text and hit not in strong
        )
        score = 2 * len(strong) + len(weak)
        # 一个强信号即可；纯弱信号至少三个才够保守。
        if not strong and score < 3:
            continue
        key = (score, len(strong), profile.id)
        if best_key is None or key > best_key:
            best, best_key = profile, key
            best_signals = tuple(dict.fromkeys((*strong, *weak)))
    return best, best_key, best_signals, network_hits


_NETWORK_MARKER_TUPLE = (_NETWORK_MARKER,)


def _profiles(
    overrides: Mapping[str, ScenarioProfile] | None,
) -> dict[str, ScenarioProfile]:
    """以内置 profile 为底，只应用已存在 id 的覆盖，忽略多余键。"""
    profiles = dict(BUILTIN_PROFILES)
    for profile_id, profile in (overrides or {}).items():
        if profile_id in profiles:
            profiles[profile_id] = profile
    return profiles


def _hits(profile: ScenarioProfile, text: str) -> Iterable[str]:
    """按定义顺序产出该 profile 在文本里命中的强/弱信号。"""
    return (
        hit
        for hit in (*profile.strong_hints, *profile.weak_hints)
        if hit and hit in text
    )


def _file_count_allows(profile: ScenarioProfile, file_count: int) -> bool:
    """检查文件数是否落在 profile 的规模约束内。

    文件数未知（0）时不做规模判断；规则只做高置信约束。
    """
    if file_count <= 0:
        return True
    if profile.min_files and file_count < profile.min_files:
        return False
    if profile.max_files and file_count > profile.max_files:
        return False
    return True
