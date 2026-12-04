"""按需读取技能正文与 references。

只允许文本类型；路径必须落在技能目录内；管理员版本会对照 `manifest.json`
校验文件哈希；输出前统一脱敏。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Any

from ubismart.platform.observability import inc
from ubismart.security.secrets import redact_secrets
from ubismart.skills.index import METADATA_NAME, SKILL_MANIFEST, SkillEntry

_TEXT_SUFFIXES = {".md", ".txt", ".json", ".yaml", ".yml"}


class SkillUnavailable(RuntimeError):
    """技能不存在、路径非法或哈希不符。"""


def find_entry(entries: list[SkillEntry], name: str) -> SkillEntry:
    """按 skill_id 或显示名查找条目；找不到抛 ``SkillUnavailable``。"""
    text = str(name or "").strip()
    for entry in entries:
        if entry.skill_id == text or entry.name == text:
            return entry
    raise SkillUnavailable(f"技能不存在：{text or '（空）'}")


def _normalize_resource(resource: str) -> str:
    """把请求的资源路径收敛成技能包内的相对路径。

    空值默认读 SKILL.md；拒绝反斜杠、绝对路径、NUL 与 ``..``，且只允许
    SKILL.md 或 ``references/`` 下的文本后缀，防止读到包外文件或二进制。
    """
    text = str(resource or "").strip()
    if not text:
        return SKILL_MANIFEST
    if "\\" in text or text.startswith("/") or "\x00" in text:
        raise SkillUnavailable("非法资源路径")
    path = PurePosixPath(text)
    if any(part in {"..", ""} for part in path.parts):
        raise SkillUnavailable("非法资源路径")
    normalized = path.as_posix()
    if normalized == SKILL_MANIFEST:
        return normalized
    if not normalized.startswith("references/"):
        raise SkillUnavailable("只能读取 SKILL.md 或 references/ 下的文本")
    if path.suffix.lower() not in _TEXT_SUFFIXES:
        raise SkillUnavailable("只允许读取文本类型资源")
    return normalized


def _file_hashes(base: Path) -> dict[str, str]:
    """读取 ``manifest.json`` 的 ``files`` 列表，返回 ``path -> sha256``。

    清单缺失或结构不对时返回空 dict，由调用方决定如何处理（管理员技能会
    因缺少哈希而拒绝加载）。
    """
    try:
        payload = json.loads(
            (base / METADATA_NAME).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return {}
    files = payload.get("files")
    if not isinstance(files, list):
        return {}
    hashes: dict[str, str] = {}
    for item in files:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        sha = str(item.get("sha256") or "")
        if path and sha:
            hashes[path] = sha
    return hashes


def read_skill(
    entries: list[SkillEntry],
    name: str,
    resource: str = "",
    *,
    max_chars: int = 16_000,
) -> dict[str, Any]:
    """读取技能正文或 references 资源，返回结构化结果。

    路径先经白名单收敛并在 realpath 后再次校验落在技能目录内；管理员技能
    还会对照 ``manifest.json`` 校验文件哈希。内容超预算时截断，返回前统一
    脱敏。任何不合法或读失败都抛 ``SkillUnavailable``。
    """
    entry = find_entry(entries, name)
    rel = _normalize_resource(resource)
    base = Path(entry.path)
    target = (base / rel).resolve()
    try:
        target.relative_to(base.resolve())
    except ValueError as exc:
        raise SkillUnavailable("资源路径越界") from exc
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise SkillUnavailable(f"技能文件缺失：{rel}") from exc

    if entry.source == "admin":
        expected = _file_hashes(base).get(rel)
        if not expected:
            inc("skill_index_errors_total", {"reason": "hash_missing"})
            raise SkillUnavailable("技能清单缺少文件哈希")
        digest = hashlib.sha256(raw).hexdigest()
        if digest != expected:
            inc("skill_index_errors_total", {"reason": "hash_mismatch"})
            raise SkillUnavailable("技能文件哈希不符，已拒绝加载")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillUnavailable("技能文件必须是 UTF-8 文本") from exc
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars] + "\n…（技能内容已截断）"
    return {
        "name": entry.name,
        "skill_id": entry.skill_id,
        "version": entry.version,
        "source": entry.source,
        "resource": rel,
        "content": redact_secrets(text),
        "truncated": truncated,
    }


__all__ = [
    "SkillUnavailable",
    "find_entry",
    "read_skill",
]
