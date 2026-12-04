"""显式网络实验档的守卫（RFC-0013 P3 / ADR-0046）。

重点：默认不改变任何分级；lab 只把显式网段内的少数命令降到 L2；
危险模式、写文件选项与主机名仍走原策略。
"""

from __future__ import annotations

import pytest

from ubismart.config import Settings, apply_security_profile
from ubismart.graph.nodes.approve import tool_level
from ubismart.sandbox.policy import CommandLevel, classify
from ubismart.security.lab_network import build_lab_network


def _lab(**kwargs):
    """用固定的 lab 网段与端口构造网络策略，供分类用例复用。"""
    return build_lab_network(
        "lab",
        "10.0.0.0/24,fd00::/64",
        "53,80,443",
        **kwargs,
    )


def test_default_policy_is_unchanged() -> None:
    """默认档不生成 lab 策略，ping 仍按危险命令处理。"""
    assert build_lab_network("default", "10.0.0.0/24", "80") is None
    assert classify("ping -c 1 10.0.0.5").level == CommandLevel.DANGER


def test_ping_inside_allowed_cidr_is_l2() -> None:
    """显式网段内的 ping 被降到 L2（变更性），仍需用户确认。"""
    lab = _lab()

    result = lab.classify_segment("ping -c 1 10.0.0.5")
    assert result is not None and result[0] == 2
    assert classify("ping -c 1 10.0.0.5", lab_network=lab).level == CommandLevel.MUTATE


def test_ping_outside_or_hostname_falls_back() -> None:
    """网段外地址与主机名都不在放行范围，回落为危险等级。"""
    lab = _lab()

    assert lab.classify_segment("ping -c 1 8.8.8.8") is None
    assert lab.classify_segment("ping -c 1 example.com") is None
    assert classify("ping -c 1 8.8.8.8", lab_network=lab).level == CommandLevel.DANGER


def test_curl_requires_allowed_ip_and_port() -> None:
    """curl 必须同时命中允许的 IP 与端口，否则不放行。"""
    lab = _lab()

    assert lab.classify_segment("curl http://10.0.0.5/") is not None
    assert lab.classify_segment("curl http://10.0.0.5:8080/") is None
    assert lab.classify_segment("curl https://example.com/") is None


def test_curl_cannot_write_files_through_lab_policy() -> None:
    """带写文件参数的 curl/wget 不享受降级：写盘仍是高风险动作。"""
    lab = _lab()

    assert lab.classify_segment("curl -o out.html http://10.0.0.5/") is None
    assert lab.classify_segment("curl -O http://10.0.0.5/x") is None
    assert lab.classify_segment("curl -T secret.txt http://10.0.0.5/") is None
    assert lab.classify_segment("wget -O out http://10.0.0.5/") is None


def test_dig_requires_ip_targets() -> None:
    """dig 只对显式 IP 目标降级，主机名解析不放行。"""
    lab = _lab()

    assert lab.classify_segment("dig @10.0.0.53 10.0.0.5") is not None
    assert lab.classify_segment("dig example.com") is None


def test_local_observation_and_ip_show_only() -> None:
    """只读的本地观测（ss）与 `ip ... show` 放行，改接口状态的不放行。"""
    lab = _lab()

    assert lab.classify_segment("ss -tunap") is not None
    assert lab.classify_segment("ip addr show") is not None
    assert lab.classify_segment("ip link set eth0 down") is None


def test_capture_is_off_by_default_and_never_writes() -> None:
    """抓包默认关闭；显式开启后也不能带 `-w` 落盘。"""
    assert _lab().classify_segment("tcpdump host 10.0.0.5") is None

    lab = _lab(allow_capture=True)
    assert lab.classify_segment("tcpdump host 10.0.0.5") is not None
    assert lab.classify_segment("tcpdump -w out.pcap host 10.0.0.5") is None


def test_danger_patterns_are_not_overridden() -> None:
    """危险模式优先于 lab 放行：`iptables -F` 即便跟放行的 ping 串在一起仍判危险。"""
    lab = _lab()

    assert (
        classify("iptables -F", lab_network=lab).level
        == CommandLevel.DANGER
    )
    assert (
        classify("ping 10.0.0.5 && iptables -F", lab_network=lab).level
        == CommandLevel.DANGER
    )


def test_tool_level_accepts_lab_policy() -> None:
    """`tool_level` 接受 lab 策略：放行命令降到 L2，危险命令保持 L3。"""
    lab = _lab()

    assert (
        tool_level("shell_exec", {"command": "ping 10.0.0.5"}, lab_network=lab)
        == CommandLevel.MUTATE
    )
    assert (
        tool_level("shell_exec", {"command": "iptables -F"}, lab_network=lab)
        == CommandLevel.DANGER
    )


def test_lab_config_requires_cidrs_and_valid_values() -> None:
    """lab 档必须给网段；非法网段/端口要报错，合法配置通过校验。"""
    with pytest.raises(ValueError, match="AGENT_NET_ALLOW_CIDRS"):
        apply_security_profile(
            Settings(_env_file=None, net_profile="lab", net_allow_cidrs="")
        )

    with pytest.raises(ValueError, match="非法网段"):
        apply_security_profile(
            Settings(
                _env_file=None,
                net_profile="lab",
                net_allow_cidrs="10.0.0.0/not-a-cidr",
            )
        )

    with pytest.raises(ValueError, match="非法端口"):
        apply_security_profile(
            Settings(
                _env_file=None,
                net_profile="lab",
                net_allow_cidrs="10.0.0.0/24",
                net_allow_ports="70000",
            )
        )

    settings = apply_security_profile(
        Settings(
            _env_file=None,
            net_profile="lab",
            net_allow_cidrs="10.0.0.0/24",
        )
    )
    assert settings.net_profile == "lab"
