"""显式网络实验档的命令守卫（RFC-0013 P3）。

只在 `AGENT_NET_PROFILE=lab` 且配置了 `AGENT_NET_ALLOW_CIDRS` 时生效。
它**不放宽危险模式**（iptables/nft/`curl|bash` 仍在 DANGER 之前被拦下），
只把一小批实验命令从“未登记 → L3”降到 L2，并把目标限制在显式网段内。

保守点写清楚：
- 只接受 IP 字面量；主机名一律不判定，回落到原策略（通常是 L3）。
- 拒绝会写文件的选项（`curl -o/-O/-T`、`tcpdump -w/-r` 等），避免绕过
  文件工具的快照与审查。
- 不做 DNS 解析、不猜命令语义；解析失败一律返回 None。
"""

from __future__ import annotations

import ipaddress
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

# 与 sandbox.policy.CommandLevel.MUTATE 对齐；不 import policy，避免循环依赖。
LAB_LEVEL = 2

_Handler = Callable[[str, list[str], str], tuple[int, str] | None]
_CAPTURE = {"tcpdump"}
_LOCAL_INFO = {"ss", "netstat"}
_IP_SHOW_SUBCOMMANDS = {"addr", "address", "route", "link"}
_CURL_WRITE_OPTS = {
    "-o", "-O", "--output", "--output-dir", "-P", "--directory-prefix",
    "-c", "--cookie-jar", "-K", "--config", "-T", "--upload-file",
    "--trace", "--trace-ascii", "--stderr",
}
_WGET_WRITE_OPTS = {
    "-O", "--output-document", "-P", "--directory-prefix",
    "-o", "--output-file", "-a", "--append-output",
    "--config", "--save-cookies", "--load-cookies", "-e",
}
@dataclass(frozen=True, slots=True)
class LabNetworkPolicy:
    """显式网络实验档的判定结果：允许的网段、端口与是否允许抓包。

    对应 `AGENT_NET_PROFILE=lab` + `AGENT_NET_ALLOW_CIDRS`：只把一小批
    命令从 L3 降到 L2，且目标必须落在显式网段内。它不提供 netns/veth
    或内核级隔离，也不防同网段嗅探（见 THREAT_MODEL §5.2 / ADR-0046）。
    """

    networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
    ports: frozenset[int]
    allow_capture: bool = False

    @property
    def enabled(self) -> bool:
        """是否确有可用网段；空网段等于未启用。"""
        return bool(self.networks)

    def classify_segment(self, segment: str) -> tuple[int, str] | None:
        """返回 `(level, reason)`；None 表示交回原策略。

        只有识别到受支持命令、且目标全部落在显式网段/端口内时，才返回
        `(LAB_LEVEL, reason)`；含命令替换、换行、无法解析或目标越界的情况
        一律返回 None，让它回到更严格的默认分级（通常 L3）。
        """
        if not self.enabled:
            return None
        text = str(segment or "").strip()
        if not text or "$(" in text or "`" in text or "\n" in text:
            return None
        try:
            tokens = shlex.split(text, posix=True)
        except ValueError:
            return None
        if not tokens:
            return None
        name = tokens[0].rsplit("/", 1)[-1]
        handler = self._handlers().get(name)
        if handler is None:
            return None
        return handler(name, tokens[1:], segment)

    def _handlers(self) -> dict[str, _Handler]:
        """命令名到处理函数的映射；抓包仅在 `allow_capture` 时注册。"""
        handlers: dict[str, _Handler] = {
            "ping": lambda name, args, segment: self._ping(args, segment),
            "curl": self._http,
            "wget": self._http,
            "dig": lambda name, args, segment: self._dig(args, segment),
            "ip": lambda name, args, segment: self._ip(args, segment),
            "traceroute": self._trace,
            "tracepath": self._trace,
        }
        for name in _LOCAL_INFO:
            handlers[name] = self._local_info
        if self.allow_capture:
            for name in _CAPTURE:
                handlers[name] = lambda n, args, segment: self._capture(
                    args, segment
                )
        return handlers

    def _local_info(
        self, name: str, args: list[str], segment: str
    ) -> tuple[int, str]:
        """`ss`/`netstat` 这类本地观测命令：不涉及目标网段，直接放行到 L2。"""
        return (LAB_LEVEL, f"{name} 属于显式网络实验档的本地观测")

    def _trace(
        self, name: str, args: list[str], segment: str
    ) -> tuple[int, str] | None:
        """`traceroute`/`tracepath`：所有 IP 目标都须在允许网段内。"""
        return self._target_command(name, args, segment, port=None)

    def _allowed(self, raw: str) -> bool:
        """IP 字面量是否落在任一允许网段；非 IP（主机名）一律视为不允许。"""
        try:
            addr = ipaddress.ip_address(raw.strip("[]"))
        except ValueError:
            return False
        return any(addr in network for network in self.networks)

    def _ip_allowed(self, raw: str, *, port: int | None = None) -> bool:
        """在 `_allowed` 基础上再校验端口；`port=None` 表示不检查端口。"""
        if not self._allowed(raw):
            return False
        return port is None or port in self.ports

    def _ping(self, args: list[str], segment: str) -> tuple[int, str] | None:
        """校验 ping 参数：拒绝洪泛 `-f`、计数 > 100，且所有目标须在网段内。"""
        if "-f" in args:
            return None
        targets: list[str] = []
        count = 0
        opts_with_value = {"-c", "-i", "-W", "-w", "-s", "-t"}
        index = 0
        while index < len(args):
            arg = args[index]
            if arg in opts_with_value:
                if arg == "-c" and index + 1 < len(args):
                    count = _as_int(args[index + 1])
                index += 2
                continue
            if arg.startswith("-"):
                index += 1
                continue
            targets.append(arg)
            index += 1
        if not targets or count > 100:
            return None
        if not all(self._ip_allowed(item) for item in targets):
            return None
        return (LAB_LEVEL, "ping 目标在 AGENT_NET_ALLOW_CIDRS 内")

    def _http(
        self, name: str, args: list[str], segment: str
    ) -> tuple[int, str] | None:
        """校验 curl/wget：拒绝写文件选项，且目标主机与端口须在允许范围。"""
        if self._has_write_option(name, args):
            return None
        target = _http_target(args)
        if not target:
            return None
        host, port = target
        if not self._ip_allowed(host, port=port):
            return None
        return (LAB_LEVEL, f"{name} 目标在显式网段与端口内")

    def _has_write_option(self, name: str, args: list[str]) -> bool:
        """是否带了会写盘/读配置的选项（`-o`/`-O`/`--config` 等）。

        放开这类选项会绕过文件工具的快照与审查，因此一旦出现就交回原策略。
        """
        banned = _CURL_WRITE_OPTS if name == "curl" else _WGET_WRITE_OPTS
        attached = (
            ("-o", "-O", "-c", "-K", "-T")
            if name == "curl"
            else ("-O", "-P", "-o", "-a")
        )
        for arg in args:
            if arg in banned or any(arg.startswith(opt + "=") for opt in banned):
                return True
            if arg.startswith(attached) and len(arg) > 2:
                return True
        return False

    def _dig(self, args: list[str], segment: str) -> tuple[int, str] | None:
        """校验 dig：拒绝 `-f`，且所有 `@server`/查询目标须在网段内（端口 53）。"""
        if "-f" in args:
            return None
        targets: list[str] = []
        skip_next = False
        for arg in args:
            if skip_next:
                skip_next = False
                continue
            if arg in {"-t", "-c", "-p", "-q"}:
                skip_next = True
                continue
            if arg.startswith("+") or arg.startswith("-"):
                continue
            targets.append(arg.lstrip("@"))
        if not targets or not all(self._ip_allowed(item, port=53) for item in targets):
            return None
        return (LAB_LEVEL, "dig 目标在显式网段内")

    def _ip(self, args: list[str], segment: str) -> tuple[int, str] | None:
        """只放行 `ip <addr|address|route|link> show` 这类只读观测。"""
        if len(args) < 2:
            return None
        if args[0] not in _IP_SHOW_SUBCOMMANDS or args[1] != "show":
            return None
        return (LAB_LEVEL, "ip ... show 属于显式网络实验档的本地观测")

    def _target_command(
        self,
        name: str,
        args: list[str],
        segment: str,
        *,
        port: int | None,
    ) -> tuple[int, str] | None:
        """通用：抽取参数里的 IP 目标，全部在允许网段内才放行。"""
        targets = [arg for arg in args if _looks_like_ip(arg)]
        if not targets or not all(self._ip_allowed(item, port=port) for item in targets):
            return None
        return (LAB_LEVEL, f"{name} 目标在显式网段内")

    def _capture(self, args: list[str], segment: str) -> tuple[int, str] | None:
        """tcpdump 仅在显式允许抓包时放行，禁止 `-w`/`-r`（写/读 pcap 文件）。"""
        if any(arg in {"-w", "-r"} for arg in args):
            return None
        targets = [arg for arg in args if _looks_like_ip(arg)]
        if targets and not all(self._ip_allowed(item) for item in targets):
            return None
        return (LAB_LEVEL, "tcpdump 在显式网络实验档内（仅 stdout）")


def build_lab_network(
    profile: str,
    cidrs: str,
    ports: str,
    *,
    allow_capture: bool = False,
) -> LabNetworkPolicy | None:
    """从配置构造策略；非 lab 档或没有网段时返回 None。

    参数:
        profile: 网络档名，只有 `lab` 才启用。
        cidrs: 逗号分隔的允许网段，比如 `192.168.1.0/24`。
        ports: 逗号分隔的允许端口；为空时默认 53/80/443。
        allow_capture: 是否允许 tcpdump 抓包。

    返回:
        构造好的策略；未启用时返回 None。

    异常:
        ValueError: 网段或端口非法（配置错误应显式报出，不静默忽略）。
    """
    if str(profile or "").strip().lower() != "lab":
        return None
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in str(cidrs or "").split(","):
        item = raw.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            raise ValueError(f"AGENT_NET_ALLOW_CIDRS 含非法网段：{item}") from exc
    if not networks:
        return None
    parsed_ports: set[int] = set()
    for raw in str(ports or "").split(","):
        item = raw.strip()
        if not item:
            continue
        if not item.isdigit() or not 0 < int(item) < 65536:
            raise ValueError(f"AGENT_NET_ALLOW_PORTS 含非法端口：{item}")
        parsed_ports.add(int(item))
    if not parsed_ports:
        parsed_ports = {53, 80, 443}
    return LabNetworkPolicy(
        networks=tuple(networks),
        ports=frozenset(parsed_ports),
        allow_capture=bool(allow_capture),
    )


def lab_network_from_settings(settings: object) -> LabNetworkPolicy | None:
    """从 Settings 构造；非 lab 档或不可信/生产档返回 None。

    untrusted/production/ops 档强制不启用实验网络，避免把“实验放行”
    叠加到本就需要收紧的隔离档位上。
    """
    if str(getattr(settings, "security_profile", "local") or "").strip().lower() in {
        "untrusted",
        "production",
        "ops",
    }:
        return None
    return build_lab_network(
        str(getattr(settings, "net_profile", "default") or "default"),
        str(getattr(settings, "net_allow_cidrs", "") or ""),
        str(getattr(settings, "net_allow_ports", "") or ""),
        allow_capture=bool(getattr(settings, "net_allow_capture", False)),
    )


def _looks_like_ip(value: str) -> bool:
    """是否是合法 IP 字面量；主机名不算（交给原策略判定）。"""
    try:
        ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    return True


def _http_target(args: list[str]) -> tuple[str, int] | None:
    """从 curl/wget 参数里取第一个 HTTP(S) 目标，返回 `(host, port)`。

    裸 IP 按端口 80 处理；非 http(s) scheme、缺主机或畸形 URL 返回 None。
    """
    target = ""
    for arg in args:
        if arg.startswith("-"):
            continue
        if arg.startswith(("http://", "https://")) or _looks_like_ip(arg):
            target = arg
            break
    if not target:
        return None
    if _looks_like_ip(target):
        return target, 80
    try:
        parts = urlsplit(target)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not host:
        return None
    return host, port


def _as_int(value: str) -> int:
    """宽松解析整数，失败返回 0（用于 ping 计数等保守上限判断）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
