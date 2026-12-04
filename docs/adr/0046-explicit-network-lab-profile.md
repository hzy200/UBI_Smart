# ADR-0046：网络实验档必须显式开启并按 CIDR 收紧

- **Status**：accepted
- **Date**：2026-12-02
- **Deciders**：项目作者
- **Owner**：项目作者

## Context

默认策略把未登记命令按 L3 处理，`iptables/nft/ufw`、`nc -e`、`curl|bash`
都命中危险模式。这让网络实验“能做但每条都要人工确认”，而 `approval_mode=approve`
（`-y`）只自动放行 L2，实验类任务因此很难自动化。

直接放宽网络命令会破坏两条既有边界：

1. 模型写一个命令就能访问任意主机/端口；
2. 自动批准会把“逐条确认”变成“默认放行”。

候选方案：

1. **把 ping/curl/dig 等直接登记为 L2**：简单，但目标不受限，等于放开网络。
2. **全局网络白名单**：配置复杂，且与“不可信仓库默认禁网”相互打架。
3. **显式网络实验档**：只有 `AGENT_NET_PROFILE=lab` + `AGENT_NET_ALLOW_CIDRS`
   才启用，只对一小批命令放宽到 L2，目标必须是白名单网段内的 IP 字面量。

## Decision

选择方案 3：

- `net_profile` 默认 `default`；`lab` 必须同时配置 CIDR，否则启动时报错。
- 只覆盖 `ping/curl/wget/dig/ss/netstat/ip ... show/traceroute/tracepath`；
  `tcpdump` 需 `AGENT_NET_ALLOW_CAPTURE=true`，且禁止 `-w/-r`。
- 只接受 IP 字面量；主机名不解析、不猜测，回落到原策略（通常 L3）。
- 拒绝 `curl -o/-O/-T`、`wget -O/-P`、`dig -f` 等会写文件或读文件的选项，
  避免绕过文件工具的快照与审查。
- 危险模式仍然最先拦截：`iptables`、`nc -e`、`curl|bash` 等即使 lab 档也是 L3。
- `untrusted` / `production/ops` 不因 lab 档改变：它们仍强制 bwrap + 禁网。

## Consequences

### 好的

- 网络实验可在显式网段内自动执行 L2 命令，其他路径完全不变。
- 配置错误（缺 CIDR、非法 CIDR/端口）在启动时失败，而不是静默放宽。
- 主机名、写文件选项与危险命令仍保持保守。

### 坏的 / 代价

- 只支持 IP 字面量，实验脚本需要先解析/写死地址。
- 抓包默认关闭；开启后仍可能看到同网段敏感流量，需要用户自行承担。
- `curl -d @file` 这类“读本地文件上传”的形态没有逐一枚举；显式 lab 网段内
  仍可能外传数据，必须靠用户配置与审计兜底。
- 该档不提供内核级网络命名空间隔离；依赖部署侧或 WSL 网络配置。

### 中性 / 需要留意

- `AGENT_NET_PROFILE=lab` 与 `AGENT_SECURITY_PROFILE` 正交；不要把 lab 当成
  untrusted 的替代品。
- 网络实验产生的流量与端口不进入工作区快照，审计仍按 `tool_call` 记录命令。

## 复核

- **Verified by**：
  - `pytest -m "not wsl and not wsl_env and not llm" tests/unit/test_lab_network.py`
  - `pytest -m "not wsl and not wsl_env and not llm" tests/unit/test_policy.py`
- **Revisit when**：
  - 需要支持主机名、域名白名单或代理；
  - 需要 netns/veth 等内核级实验环境；
  - 决定把 lab 档接入自动场景选择（必须先改本 ADR 与威胁模型）。
