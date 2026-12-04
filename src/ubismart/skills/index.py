"""技能索引：内置 + 管理员仓库，按预算渲染为系统提示的一段。

管理员索引来自共享只读卷的 `index.json`；索引缺失/损坏时只回退内置技能，
不扫描目录（REQ-278）。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ubismart.platform.observability import inc
from ubismart.protocol.skill_manifest import (
    NAME_RE,
    VERSION_RE,
    manifest_from_text,
)

_LOG = logging.getLogger(__name__)
BUILTIN_ROOT = Path(__file__).resolve().parent / "builtin"
INDEX_NAME = "index.json"
METADATA_NAME = "manifest.json"
SKILL_MANIFEST = "SKILL.md"

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")
_SOURCE_PRIORITY = {"admin": 0, "builtin": 1}


@dataclass(frozen=True)
class SkillEntry:
    """索引中的一条技能条目：只含渲染提示词所需的元数据与来源信息。

    ``path`` 指向技能目录（内置为 wheel 内路径，管理员为共享卷内路径）；
    ``sha256`` 仅管理员技能有值，用于加载时校验包完整性。
    """

    skill_id: str
    name: str
    description: str
    when_to_use: str
    version: str
    source: str
    path: str
    sha256: str = ""


def load_entries(
    *,
    repo_root: str | Path | None,
    builtin_root: str | Path | None = BUILTIN_ROOT,
) -> list[SkillEntry]:
    """合并内置与管理员技能，同 id 时管理员覆盖内置。

    返回顺序按来源优先级（管理员在前）再按 id，保证提示词渲染稳定。
    """
    entries: dict[str, SkillEntry] = {}
    for entry in _builtin_entries(builtin_root):
        entries[entry.skill_id] = entry
    for entry in _admin_entries(repo_root):
        entries[entry.skill_id] = entry
    return sorted(
        entries.values(),
        key=lambda item: (
            _SOURCE_PRIORITY.get(item.source, 9),
            item.skill_id,
        ),
    )


def _builtin_entries(root: str | Path | None) -> list[SkillEntry]:
    """扫描内置技能目录，逐个解析 SKILL.md；目录名须与清单 name 一致。

    单条清单损坏只告警跳过，不影响其余内置技能。
    """
    if root is None:
        return []
    base = Path(root)
    if not base.is_dir():
        return []
    entries: list[SkillEntry] = []
    for directory in sorted(base.iterdir()):
        if not directory.is_dir():
            continue
        manifest_path = directory / SKILL_MANIFEST
        try:
            text = manifest_path.read_text(encoding="utf-8")
            manifest = manifest_from_text(text)
        except (OSError, ValueError) as exc:
            _LOG.warning("内置技能清单不可用：%s (%s)", directory, exc)
            continue
        if manifest.name != directory.name:
            _LOG.warning(
                "内置技能目录名与 name 不一致：%s != %s",
                directory.name,
                manifest.name,
            )
            continue
        entries.append(
            SkillEntry(
                skill_id=manifest.name,
                name=manifest.name,
                description=manifest.description,
                when_to_use=manifest.when_to_use,
                version=manifest.version,
                source="builtin",
                path=str(directory),
            )
        )
    return entries


def _admin_entries(root: str | Path | None) -> list[SkillEntry]:
    """只从 ``index.json`` 读取管理员技能，不扫描目录（REQ-278）。

    索引缺失视为“没有管理员技能”；索引损坏时告警并计入指标后返回空。
    """
    if not root:
        return []
    base = Path(root)
    index_path = base / INDEX_NAME
    if not index_path.is_file():
        return []
    try:
        payload = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _LOG.warning("技能索引不可用：%s", exc)
        inc("skill_index_errors_total", {"reason": "invalid"})
        return []
    if not isinstance(payload, dict) or not isinstance(
        payload.get("skills"), dict
    ):
        _LOG.warning("技能索引格式错误：%s", index_path)
        inc("skill_index_errors_total", {"reason": "invalid"})
        return []

    entries: list[SkillEntry] = []
    for skill_id, raw in payload["skills"].items():
        entry = _admin_entry(base, str(skill_id), raw)
        if entry is not None:
            entries.append(entry)
    return entries


def _admin_entry(
    base: Path, skill_id: str, raw: Any
) -> SkillEntry | None:
    """校验并规范化一条管理员索引项；任一项不合法就返回 ``None``。

    校验失败只记指标、不让整份索引加载失败：一条坏数据不应该拖垮其余技能。
    """
    if not NAME_RE.match(skill_id) or not isinstance(raw, dict):
        inc("skill_index_errors_total", {"reason": "invalid"})
        return None
    version = str(raw.get("version") or "").strip()
    storage_key = str(raw.get("storage_key") or "").strip()
    sha256 = str(raw.get("sha256") or "").strip()
    # storage_key 会拼进真实路径：先挡掉 ``..``、绝对路径与反斜杠，
    # 下面再用 relative_to 做一次 realpath 兜底，防止越出共享卷。
    if (
        not VERSION_RE.match(version)
        or not storage_key
        or not sha256
        or ".." in storage_key
        or storage_key.startswith("/")
        or "\\" in storage_key
    ):
        inc("skill_index_errors_total", {"reason": "invalid"})
        return None
    directory = (base / storage_key).resolve()
    try:
        directory.relative_to(base.resolve())
    except ValueError:
        inc("skill_index_errors_total", {"reason": "invalid"})
        return None
    metadata_path = directory / METADATA_NAME
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        inc("skill_index_errors_total", {"reason": "missing"})
        return None
    if str(metadata.get("sha256") or "") != sha256:
        _LOG.warning("技能包哈希与索引不一致：%s@%s", skill_id, version)
        inc("skill_index_errors_total", {"reason": "hash_mismatch"})
        return None
    if not (directory / SKILL_MANIFEST).is_file():
        inc("skill_index_errors_total", {"reason": "missing"})
        return None
    return SkillEntry(
        skill_id=skill_id,
        name=str(raw.get("name") or skill_id),
        description=str(raw.get("description") or "")[:200],
        when_to_use=str(raw.get("when_to_use") or "")[:300],
        version=version,
        source="admin",
        path=str(directory),
        sha256=sha256,
    )


def _tokens(text: str) -> set[str]:
    """切成拉丁词与单个汉字，供后续做廉价的子串匹配。"""
    return set(_TOKEN_RE.findall(str(text or "").lower()))


def select_entries(
    entries: list[SkillEntry],
    *,
    query: str = "",
    step_kind: str = "",
    max_skills: int = 32,
) -> list[SkillEntry]:
    """按请求/步骤挑技能；同分时管理员优先，再按名称。"""
    if max_skills <= 0:
        return []
    query_tokens = _tokens(query)
    step_tokens = _tokens(step_kind)
    scored = []
    for entry in entries:
        haystack = (
            f"{entry.name} {entry.description} {entry.when_to_use}".lower()
        )
        score = 2 * sum(1 for token in query_tokens if token in haystack)
        score += sum(1 for token in step_tokens if token in haystack)
        scored.append((score, entry))
    scored.sort(
        key=lambda item: (
            -item[0],
            _SOURCE_PRIORITY.get(item[1].source, 9),
            item[1].name,
        )
    )
    return [entry for _score, entry in scored[:max_skills]]


def render_index(
    entries: list[SkillEntry],
    *,
    max_chars: int = 4_000,
    truncated: bool = False,
) -> str:
    """把技能条目渲染成系统提示里的一行式索引，按字符预算截断。

    宁可少列几条也不超预算；被截断时补一行说明剩余数量，避免模型误以为
    索引就是全部技能。
    """
    if not entries:
        return ""
    header = (
        "可用技能（按需用 skill_read 读取正文；不要凭名字猜内容）："
    )
    lines = [header]
    total = len(header)
    shown = 0
    for entry in entries:
        when = f"（when: {entry.when_to_use}）" if entry.when_to_use else ""
        line = f"- {entry.name}: {entry.description}{when}"
        if total + len(line) + 1 > max_chars:
            truncated = True
            break
        lines.append(line)
        total += len(line) + 1
        shown += 1
    if truncated:
        lines.append(f"…（其余 {len(entries) - shown} 个技能未展示）")
    return "\n".join(lines)


def skill_index(
    *,
    repo_root: str | Path | None,
    builtin_root: str | Path | None = BUILTIN_ROOT,
    query: str = "",
    step_kind: str = "",
    max_skills: int = 32,
    max_chars: int = 4_000,
) -> str:
    """一次 run 的索引文本；任何异常都回退为空串（内置仍可能返回）。"""
    try:
        entries = load_entries(
            repo_root=repo_root, builtin_root=builtin_root
        )
    except Exception as exc:  # noqa: BLE001 - 索引失败不阻断运行
        _LOG.warning("技能索引加载失败：%s", exc)
        inc("skill_index_errors_total", {"reason": "load"})
        return ""
    selected = select_entries(
        entries,
        query=query,
        step_kind=step_kind,
        max_skills=max_skills,
    )
    return render_index(
        selected,
        max_chars=max_chars,
        truncated=len(selected) < len(entries),
    )


__all__ = [
    "BUILTIN_ROOT",
    "SkillEntry",
    "load_entries",
    "render_index",
    "select_entries",
    "skill_index",
]
