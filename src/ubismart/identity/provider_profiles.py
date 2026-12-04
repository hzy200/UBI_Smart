"""GUI 管理的 provider 档案（Phase 4）。

不保存 API Key：密钥仍由 OS 密钥环按 provider 名保存。档案只描述
`base_url` / `model` / 成本 / 配额 / 能力，最终合并进 `llm_providers` JSON。
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


@dataclass(slots=True)
class ProviderProfile:
    """单个 provider 的元数据：路由（base_url/model）、成本、配额与能力。

    刻意**不含 API Key**：密钥由 OS 密钥环按 provider 名保存，档案只描述
    可公开、可版本管理的字段。
    """

    name: str
    base_url: str
    model: str
    enabled: bool = True
    priority: int = 0
    input_cost_per_1m: float = 0.0
    output_cost_per_1m: float = 0.0
    max_tokens: float = 0.0
    max_cost: float = 0.0
    capabilities: list[str] = field(default_factory=list)
    task_types: list[str] = field(default_factory=list)

    def to_item(self) -> dict[str, Any]:
        """转成可 JSON 序列化的 dict，用于落盘或合并进 `llm_providers`。"""
        return asdict(self)


def profile_from_payload(payload: dict[str, Any]) -> ProviderProfile:
    """从外部 payload 校验并构造档案；字段非法时抛 `ValueError`。

    `base_url` 只允许 http(s)，数值字段不得为负；这些校验在写入前把关，
    避免把坏配置带进运行期。
    """
    name = str(payload.get("name") or "").strip()
    if not _NAME_RE.match(name):
        raise ValueError("provider 名称只允许字母、数字、_ . -（1–64）")
    base_url = str(payload.get("base_url") or "").strip().rstrip("/")
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("base_url 必须是 http(s):// 地址")
    model = str(payload.get("model") or "").strip()
    if not model:
        raise ValueError("model 不能为空")

    def _float(key: str) -> float:
        """读取非负浮点字段，非法值抛 ValueError。"""
        try:
            value = float(payload.get(key, 0) or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 必须是数字") from exc
        if value < 0:
            raise ValueError(f"{key} 不能为负")
        return value

    def _int(key: str) -> int:
        """读取非负整数字段（复用 `_float` 校验）。"""
        return int(_float(key))

    def _list(key: str) -> list[str]:
        """读取字符串数组并去除空白项。"""
        raw = payload.get(key) or []
        if not isinstance(raw, list):
            raise ValueError(f"{key} 必须是数组")
        return [str(item).strip() for item in raw if str(item).strip()]

    return ProviderProfile(
        name=name,
        base_url=base_url,
        model=model,
        enabled=bool(payload.get("enabled", True)),
        priority=_int("priority"),
        input_cost_per_1m=_float("input_cost_per_1m"),
        output_cost_per_1m=_float("output_cost_per_1m"),
        max_tokens=_float("max_tokens"),
        max_cost=_float("max_cost"),
        capabilities=_list("capabilities"),
        task_types=_list("task_types"),
    )


class ProviderProfileStore:
    """把 provider 档案以 JSON 列表持久化到单个文件。

    读写都容错：文件缺失/损坏/单条非法时返回空或跳过该条，不让一份坏数据
    阻断整个 GUI 的 provider 列表。
    """

    def __init__(self, path: str | Path) -> None:
        """记录 JSON 文件路径。"""
        self.path = Path(path)

    def load(self) -> list[ProviderProfile]:
        """读取全部档案；文件不可读或格式非法时返回空列表，坏条目逐条跳过。"""
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        rows = payload if isinstance(payload, list) else []
        profiles: list[ProviderProfile] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                profiles.append(profile_from_payload(row))
            except ValueError:
                continue
        return profiles

    def save(self, profiles: list[ProviderProfile]) -> None:
        """原子写入：先写临时文件再 `replace`，避免半截文件被后续读取。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(
            json.dumps(
                [profile.to_item() for profile in profiles],
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        temp.replace(self.path)

    def upsert(self, profile: ProviderProfile) -> list[ProviderProfile]:
        """按 name 覆盖或追加档案，写回后返回按 (priority, name) 排序的完整列表。"""
        profiles = [item for item in self.load() if item.name != profile.name]
        profiles.append(profile)
        profiles.sort(key=lambda item: (item.priority, item.name))
        self.save(profiles)
        return profiles

    def delete(self, name: str) -> list[ProviderProfile]:
        """按 name 删除档案并写回，返回剩余列表。"""
        profiles = [item for item in self.load() if item.name != name]
        self.save(profiles)
        return profiles


def merge_provider_items(
    base_raw: str, profiles: list[ProviderProfile]
) -> list[dict[str, Any]]:
    """把档案合并进环境里的 provider 列表；同名时档案字段优先。"""
    items: list[dict[str, Any]] = []
    if str(base_raw or "").strip():
        try:
            parsed = json.loads(base_raw)
        except ValueError:
            parsed = []
        items = [
            dict(item)
            for item in (parsed if isinstance(parsed, list) else [parsed])
            if isinstance(item, dict)
        ]
    by_name: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        name = str(item.get("name") or f"provider-{index}")
        item.setdefault("name", name)
        by_name[name] = item
        ordered.append(item)
    for profile in profiles:
        item = profile.to_item()
        existing = by_name.get(profile.name)
        if existing is not None:
            existing.update(item)
        else:
            ordered.append(item)
            by_name[profile.name] = item
    return ordered
