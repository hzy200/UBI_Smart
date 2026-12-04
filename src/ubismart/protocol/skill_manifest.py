"""技能包清单（SKILL.md frontmatter）的中立解析。

A2 的上传校验与 A3 的索引/加载共用这份解析；放在 `protocol/` 避免
A3 反向依赖 A2 控制面。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,31}$")


@dataclass(frozen=True)
class SkillManifest:
    """一份已校验的技能清单（SKILL.md frontmatter 的规范化结果）。

    ``frozen`` 保证加载后不被就地修改；``references`` / ``allowed_tools``
    用元组而非列表，避免可变默认值与共享引用。
    """

    name: str
    description: str
    when_to_use: str
    version: str
    references: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的字典；元组字段展开为列表。"""
        return {
            "name": self.name,
            "description": self.description,
            "when_to_use": self.when_to_use,
            "version": self.version,
            "references": list(self.references),
            "allowed_tools": list(self.allowed_tools),
        }


def parse_frontmatter(text: str) -> dict[str, Any]:
    """解析 `---` 包围的最小 YAML；只支持标量与 `[a, b]` 列表。"""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---"):
        return {}
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    data: dict[str, Any] = {}
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            end = index
            break
    if end is None:
        return {}
    for line in lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, raw = stripped.split(":", 1)
        key = key.strip().lower()
        value = raw.strip()
        if value.startswith("[") and value.endswith("]"):
            items = [
                _unquote(item.strip())
                for item in value[1:-1].split(",")
                if item.strip()
            ]
            data[key] = items
        else:
            data[key] = _unquote(value)
    return data


def _unquote(value: str) -> str:
    """去掉 YAML 标量两端成对的单/双引号；不做转义还原。"""
    text = str(value or "").strip()
    if (
        len(text) >= 2
        and text[0] == text[-1]
        and text[0] in {'"', "'"}
    ):
        return text[1:-1]
    return text


def manifest_from_text(text: str) -> SkillManifest:
    """从 SKILL.md 文本解析并校验清单；非法时抛 ValueError。"""
    meta = parse_frontmatter(text)
    name = str(meta.get("name") or "").strip()
    version = str(meta.get("version") or "").strip()
    description = str(meta.get("description") or "").strip()
    if not name or not NAME_RE.match(name):
        raise ValueError("SKILL.md 缺少合法 name")
    if not version or not VERSION_RE.match(version):
        raise ValueError("SKILL.md 缺少合法 version")
    if not description:
        raise ValueError("SKILL.md 缺少 description")

    def _list(key: str) -> tuple[str, ...]:
        """把 frontmatter 字段规范为非空字符串元组。"""
        raw = meta.get(key) or []
        if isinstance(raw, str):
            raw = [raw] if raw else []
        return tuple(str(item).strip() for item in raw if str(item).strip())

    # 截断描述与用途：异常长的 frontmatter 会挤占系统提示的预算。
    return SkillManifest(
        name=name,
        description=description[:200],
        when_to_use=str(meta.get("when_to_use") or "").strip()[:300],
        version=version,
        references=_list("references"),
        allowed_tools=_list("allowed_tools"),
    )


def manifest_from_dict(raw: dict[str, Any]) -> SkillManifest:
    """从索引/元数据字典重建清单，不做字段校验（仅用于既定可信来源）。"""
    return SkillManifest(
        name=str(raw.get("name") or ""),
        description=str(raw.get("description") or ""),
        when_to_use=str(raw.get("when_to_use") or ""),
        version=str(raw.get("version") or ""),
        references=tuple(str(item) for item in raw.get("references") or []),
        allowed_tools=tuple(
            str(item) for item in raw.get("allowed_tools") or []
        ),
    )


__all__ = [
    "NAME_RE",
    "VERSION_RE",
    "SkillManifest",
    "manifest_from_dict",
    "manifest_from_text",
    "parse_frontmatter",
]
