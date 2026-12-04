"""客户端授权与 ZX 判定。

判定顺序固定：ZX → grant 存在/撤销/过期 → scope → verb → 敏感根。
ZX 永远优先于 grant；敏感根必须逐次确认，不能靠长 TTL 宽 scope 复用。
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ubismart.host_broker.protocol import (
    DENIED_SCOPE,
    DENIED_VERB,
    DENIED_ZX,
    GRANT_EXPIRED,
    GRANT_REQUIRED,
    GRANT_REVOKED,
    SENSITIVE_ROOT,
)

# grant 的动词白名单；grant 只能授予这些动作，未知动词直接拒绝。
VERBS: frozenset[str] = frozenset(
    {"read", "write", "exec", "install", "network"}
)
# 上限 8 小时：没有长 TTL 的宽 scope；敏感根仍需逐次确认。
MAX_TTL_S = 8 * 60 * 60
DEFAULT_TTL_S = 30 * 60


def _home() -> Path:
    """当前用户 home；测试可 patch，避免把真实路径写进默认根。"""

    return Path.home()


def _onedrive_roots() -> list[str]:
    """从环境变量收集 OneDrive 根，用于敏感根判定。"""

    roots: list[str] = []
    for name in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        value = os.environ.get(name)
        if value:
            roots.append(value)
    return roots


def default_deny_roots() -> tuple[str, ...]:
    """ZX（绝对禁止根）默认清单：系统目录、凭据、浏览器 profile 等。

    这些根没有 grant 能覆盖；只是策略层的 T1 约束，真正硬边界依赖
    低权限账户 + OS ACL（Windows 没有与 bwrap 等价的隔离）。
    """

    home = _home()
    if os.name == "nt":
        roots = [
            r"C:\Windows",
            r"C:\Program Files",
            r"C:\Program Files (x86)",
            r"C:\ProgramData",
            str(home / ".ssh"),
            str(home / ".aws"),
            str(home / ".kube"),
            str(home / "AppData" / "Roaming" / "Microsoft" / "Credentials"),
            str(home / "AppData" / "Local" / "Microsoft" / "Credentials"),
            str(home / "AppData" / "Roaming" / "Microsoft" / "Protect"),
            str(home / "AppData" / "Local" / "Google" / "Chrome" / "User Data"),
            str(home / "AppData" / "Roaming" / "Mozilla" / "Firefox" / "Profiles"),
        ]
        return tuple(roots)
    return (
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/var",
        "/proc",
        "/sys",
        "/dev",
        "/root",
        str(home / ".ssh"),
        str(home / ".aws"),
        str(home / ".kube"),
        str(home / ".config" / "gcloud"),
        str(home / ".config" / "google-chrome"),
        str(home / ".mozilla" / "firefox"),
    )


def default_sensitive_roots() -> tuple[str, ...]:
    """敏感根默认清单：即使 grant 覆盖，也必须逐次本地确认（不可长 TTL 复用）。"""

    home = _home()
    roots = [
        str(home / "Documents"),
        str(home / "Desktop"),
        str(home / "Downloads"),
    ]
    roots.extend(_onedrive_roots())
    if os.name != "nt":
        roots.extend(
            [
                str(home / ".config" / "google-chrome"),
                str(home / ".mozilla" / "firefox"),
            ]
        )
    return tuple(roots)


def _norm(path: str) -> str:
    """把路径展开为大小写归一化、绝对化的比较用键（仅词法，不解析链接）。"""

    text = os.path.expandvars(os.path.expanduser(str(path).strip()))
    return os.path.normcase(os.path.normpath(os.path.abspath(text)))


def _within(path: str, root: str) -> bool:
    """判断 `path` 是否在 `root` 子树内（词法比较；不做 realpath）。"""
    try:
        return os.path.commonpath([_norm(path), _norm(root)]) == _norm(root)
    except ValueError:
        return False


def _split_roots(values: Iterable[str] | str | None) -> list[str]:
    """把逗号分隔或可迭代的根展开成绝对路径；非绝对路径直接报错。"""

    if values is None:
        return []
    if isinstance(values, str):
        items = [item.strip() for item in values.split(",")]
    else:
        items = [str(item).strip() for item in values]
    out: list[str] = []
    for item in items:
        if not item:
            continue
        expanded = os.path.expandvars(os.path.expanduser(item))
        if not os.path.isabs(expanded):
            raise ValueError(f"授权/拒绝根必须是绝对路径：{item!r}")
        out.append(os.path.normpath(expanded))
    return out


def _dedupe_roots(roots: Iterable[str]) -> tuple[str, ...]:
    """按规范化大小写键去重，保持首次出现顺序。"""

    seen: set[str] = set()
    out: list[str] = []
    for root in roots:
        key = os.path.normcase(os.path.normpath(root))
        if key not in seen:
            seen.add(key)
            out.append(os.path.normpath(root))
    return tuple(out)


def normalize_scope(path: str) -> str:
    """规范化 grant scope，并拒绝过宽的根。

    拒绝文件系统根与用户 home 根，避免一次授权等于整机访问；
    `ValueError` 表示 scope 不合法，调用方应把 grant 视为无效。
    """

    text = os.path.expandvars(os.path.expanduser(str(path).strip()))
    if not text:
        raise ValueError("scope 不能为空")
    if not os.path.isabs(text):
        raise ValueError(f"scope 必须是绝对路径：{path!r}")
    normalized = os.path.normpath(text)
    if os.path.dirname(normalized) == normalized:
        raise ValueError("不允许把文件系统根作为 scope")
    if os.path.normcase(normalized) == os.path.normcase(
        os.path.normpath(str(_home()))
    ):
        raise ValueError("不允许把用户 home 根作为 scope")
    return normalized


@dataclass(frozen=True, slots=True)
class CapabilityGrant:
    """客户端本地签发的授权凭证：`(路径前缀 × 动词)` + TTL/撤销/一次性。

    服务端只持有 `grant_id`，不持有 scope/verbs/TTL；判定时由 A2L 本地
    用对象本身复核。`sensitive=True` 表示该 grant 仅用于敏感根的逐次确认。
    """

    grant_id: str
    scope: tuple[str, ...]
    verbs: frozenset[str]
    expires_at: datetime
    issued_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    session_id: str = ""
    thread_id: str = ""
    reason: str = ""
    sensitive: bool = False
    revocable: bool = True
    revoked: bool = False
    one_shot: bool = False
    used: bool = False

    def is_expired(self, now: datetime | None = None) -> bool:
        """是否已过期；兼容无时区的 expires_at（按 naive 比较）。"""

        now = now or datetime.now(UTC)
        if self.expires_at.tzinfo is None:
            return now.replace(tzinfo=None) >= self.expires_at
        return now >= self.expires_at

    def allows_path(self, path: str) -> bool:
        """路径是否落在任一 scope 前缀内（词法比较，不解析链接）。"""

        return any(_within(path, scope) for scope in self.scope)


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """一次 grant/ZX 判定的结果；`code` 非空即拒绝原因。"""

    allowed: bool
    code: str = ""
    reason: str = ""
    verb: str = ""
    sensitive: bool = False
    grant_id: str = ""


def _deny(code: str, reason: str, *, verb: str = "", sensitive: bool = False,
          grant_id: str = "") -> PolicyDecision:
    """构造拒绝决定；默认 fail closed。"""

    return PolicyDecision(
        allowed=False,
        code=code,
        reason=reason,
        verb=verb,
        sensitive=sensitive,
        grant_id=grant_id,
    )


def _allow(*, verb: str, sensitive: bool, grant_id: str) -> PolicyDecision:
    """构造放行决定；只在本模块 `check` 所有条件通过后调用。"""

    return PolicyDecision(
        allowed=True,
        verb=verb,
        sensitive=sensitive,
        grant_id=grant_id,
    )


class GrantStore:
    """客户端本地 grant 存储；服务端不持有这里的 scope/TTL。"""

    def __init__(self) -> None:
        """初始化内存授权表与互斥锁。"""
        self._grants: dict[str, CapabilityGrant] = {}
        self._lock = threading.Lock()

    def issue(
        self,
        *,
        scope: Iterable[str],
        verbs: Iterable[str],
        ttl_s: int = DEFAULT_TTL_S,
        reason: str = "",
        session_id: str = "",
        thread_id: str = "",
        sensitive: bool = False,
        one_shot: bool = False,
        now: datetime | None = None,
    ) -> CapabilityGrant:
        """签发 grant 并登记到本地表。

        校验 scope 非空、verb 属于 `VERBS`、TTL 在 (0, MAX_TTL_S]；任一非法
        抛 `ValueError`，不生成半成品 grant（fail closed）。
        `now` 仅用于测试注入时钟。
        """

        scope_items = (scope,) if isinstance(scope, str) else tuple(scope)
        verb_items = (verbs,) if isinstance(verbs, str) else tuple(verbs)
        scopes = tuple(normalize_scope(item) for item in scope_items)
        if not scopes:
            raise ValueError("grant 至少需要一个 scope")
        normalized_verbs = frozenset(
            str(item).strip().lower() for item in verb_items if str(item).strip()
        )
        if not normalized_verbs:
            raise ValueError("grant 至少需要一个 verb")
        unknown = normalized_verbs - VERBS
        if unknown:
            raise ValueError(f"未知 verb：{sorted(unknown)}")
        ttl = int(ttl_s)
        if ttl <= 0 or ttl > MAX_TTL_S:
            raise ValueError(f"ttl_s 必须在 1..{MAX_TTL_S} 之间")
        issued = now or datetime.now(UTC)
        grant = CapabilityGrant(
            grant_id=f"g_{uuid.uuid4().hex}",
            scope=scopes,
            verbs=normalized_verbs,
            issued_at=issued,
            expires_at=issued + timedelta(seconds=ttl),
            session_id=str(session_id or ""),
            thread_id=str(thread_id or ""),
            reason=str(reason or ""),
            sensitive=bool(sensitive),
            one_shot=bool(one_shot),
        )
        with self._lock:
            self._grants[grant.grant_id] = grant
        return grant

    def get(self, grant_id: str) -> CapabilityGrant | None:
        """按 id 取 grant；不存在返回 None。"""

        with self._lock:
            return self._grants.get(str(grant_id or ""))

    def revoke(self, grant_id: str) -> bool:
        """撤销 grant；返回是否命中。撤销是本地即时生效，不通知服务端。"""

        with self._lock:
            grant = self._grants.get(str(grant_id or ""))
            if grant is None:
                return False
            self._grants[grant.grant_id] = replace(grant, revoked=True)
            return True

    def claim(self, grant_id: str, now: datetime | None = None) -> bool:
        """原子占用 one-shot grant；已用过/过期/撤销时返回 False。"""
        with self._lock:
            grant = self._grants.get(str(grant_id or ""))
            if (
                grant is None
                or grant.revoked
                or grant.used
                or grant.is_expired(now)
            ):
                return False
            if grant.one_shot:
                self._grants[grant.grant_id] = replace(grant, used=True)
            return True

    def active(self, now: datetime | None = None) -> list[CapabilityGrant]:
        """列出未撤销且未过期的 grant 快照。"""

        with self._lock:
            return [
                grant
                for grant in self._grants.values()
                if not grant.revoked and not grant.is_expired(now)
            ]

    def clear(self) -> None:
        """清空全部 grant；断线/暂停时调用，防止旧授权跨会话复用。"""

        with self._lock:
            self._grants.clear()


class HostPolicy:
    """A2L 本地授权判定器：ZX → grant → scope → verb → 敏感根。

    这是 grant/ZX 判定的唯一入口；服务端请求不构成授权，必须再次经过这里。
    `deny_roots` 是 ZX（grant 不可覆盖），`sensitive_roots` 即使有 grant
    也要求逐次本地确认（或 grant 显式标记 sensitive）。
    """

    def __init__(
        self,
        *,
        deny_roots: Iterable[str] | str | None = None,
        sensitive_roots: Iterable[str] | str | None = None,
        root_policy: str = "local_ntfs_only",
    ) -> None:
        """合并默认与自定义的拒绝或敏感根目录策略。"""
        deny = default_deny_roots() if deny_roots is None else ()
        sensitive = (
            default_sensitive_roots() if sensitive_roots is None else ()
        )
        self.deny_roots = _dedupe_roots(
            [*deny, *_split_roots(deny_roots)]
        )
        self.sensitive_roots = _dedupe_roots(
            [*sensitive, *_split_roots(sensitive_roots)]
        )
        self.root_policy = str(root_policy or "local_ntfs_only")

    @classmethod
    def from_settings(cls, settings: Any) -> HostPolicy:
        """从配置对象构造；额外根与默认清单合并，不会替换掉默认 ZX/敏感根。"""

        deny = [*default_deny_roots(), *_split_roots(settings.host_deny_roots)]
        sensitive = [
            *default_sensitive_roots(),
            *_split_roots(settings.host_sensitive_roots),
        ]
        return cls(
            deny_roots=deny,
            sensitive_roots=sensitive,
            root_policy=settings.host_root_policy,
        )

    def matching_deny_root(self, path: str) -> str:
        """返回命中的 ZX 根；未命中返回空串。"""

        for root in self.deny_roots:
            if _within(path, root):
                return root
        return ""

    def matching_sensitive_root(self, path: str) -> str:
        """返回命中的敏感根；未命中返回空串。"""

        for root in self.sensitive_roots:
            if _within(path, root):
                return root
        return ""

    def is_sensitive(self, path: str) -> bool:
        """路径是否落在敏感根内。"""

        return bool(self.matching_sensitive_root(path))

    def check(
        self,
        path: str,
        verb: str,
        grant: CapabilityGrant | None,
        *,
        sensitive_ack: bool = False,
        now: datetime | None = None,
    ) -> PolicyDecision:
        """对一次 `(path, verb, grant)` 做完整判定。

        顺序固定为 ZX → grant 存在 → 撤销 → 过期 → scope → verb → 敏感根，
        保证 ZX 永远优先于任何 grant。`sensitive_ack` 表示本次已由本地
        逐次确认敏感根；返回拒绝决定而不抛异常，便于调用方统一回传错误码。
        """

        verb = str(verb or "").strip().lower()
        if verb not in VERBS:
            return _deny(DENIED_VERB, f"未知动词：{verb!r}", verb=verb)
        deny_root = self.matching_deny_root(path)
        if deny_root:
            return _deny(
                DENIED_ZX,
                f"路径命中绝对禁止根：{deny_root}",
                verb=verb,
            )
        sensitive = self.is_sensitive(path)
        if grant is None:
            return _deny(
                GRANT_REQUIRED,
                "需要本地授权",
                verb=verb,
                sensitive=sensitive,
            )
        if grant.revoked:
            return _deny(
                GRANT_REVOKED,
                "授权已撤销",
                verb=verb,
                sensitive=sensitive,
                grant_id=grant.grant_id,
            )
        if grant.is_expired(now):
            return _deny(
                GRANT_EXPIRED,
                "授权已过期",
                verb=verb,
                sensitive=sensitive,
                grant_id=grant.grant_id,
            )
        if not grant.allows_path(path):
            return _deny(
                DENIED_SCOPE,
                "路径不在授权 scope 内",
                verb=verb,
                sensitive=sensitive,
                grant_id=grant.grant_id,
            )
        if verb not in grant.verbs:
            return _deny(
                DENIED_VERB,
                f"授权不含动词：{verb}",
                verb=verb,
                sensitive=sensitive,
                grant_id=grant.grant_id,
            )
        if sensitive and not (grant.sensitive or sensitive_ack):
            return _deny(
                SENSITIVE_ROOT,
                "敏感根需要逐次本地确认",
                verb=verb,
                sensitive=True,
                grant_id=grant.grant_id,
            )
        return _allow(verb=verb, sensitive=sensitive, grant_id=grant.grant_id)
