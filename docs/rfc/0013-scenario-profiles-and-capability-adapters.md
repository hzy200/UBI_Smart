---
layer: L2
doc_id: rfc-0013
title: 场景画像与能力适配器
owner: 项目作者
status: accepted
created: 2026-12-02
last_reviewed: 2026-12-02
review_cadence: profile 集合、解析规则、验证适配器或网络档变化时
---

# RFC-0013：场景画像与能力适配器

> 把“科研阅读 / 企业开发 / 遗留改造 / 工业 / 轻量脚本 / 网络实验 / 软件测试”
> 从散落的关键词与阈值，收敛成可配置、可评测、可回退的 **ScenarioProfile**；
> 场景只影响路径、预算、提示模块与宿主验证命令，不扩大模型权限。

## 1. 目标

- 新增 `src/ubismart/scenarios/`：内置 profile、可选覆盖文件、确定性解析器。
- 解析优先级固定为 `显式指定 > 规则信号 > fallback general`；未知/非法值
  **回退 general 并留痕**，不猜测、不中断运行。
- 场景选择可观测：状态、审计、评测 trace 都能回答“这次用了哪个场景、
  依据是什么、来自用户还是规则”。
- P0 不改变现有行为：未配置 `AGENT_SCENARIO_PROFILE` 时等价于当前系统。

## 2. 非目标

- P0 不接入 LLM 分类（保留 `AGENT_SCENARIO_LLM_RESOLVE`，默认关）。
- P0 不改提示词、不改工作流选择、不改验证命令、不改网络策略。
- 不新增自治智能体或点对点协商；编排结构保持“单主 agent + 受控 worker”。
- 不允许模型自行选择或切换场景。

## 3. 背景与证据

- 入口判定依赖 `orchestrator_min_files=30`、中文关键词
  （`orchestrator/workflow.py:51-67`）与宽度先验
  （`agents/policy.py:140-236`），领域请求（复现实验、网络实验、遗留改造）
  没有稳定信号。
- `long` 基线 5/6（2026-11-16），两轮 6/6 与 4/6，spread 33.3pp；
  worker 状态 success 2 / partial 42 / failed 20（`tests/eval/baseline_long.json`）。
  现有指标能回答“走了什么工作流”，但不能回答“每个任务为什么 partial/failed”。
- 自动验证只覆盖 pytest/cargo/go/npm/make（`tools/testrun.py`），
  企业/工业/遗留场景缺少宿主可控的验证适配层。
- 经 shell 的改动不产生快照，可能逃过 review（`docs/ARCHITECTURE.md` §7），
  是场景适配之外的质量盲区。
- 语义级幻觉没有系统性度量（ADR-0041 已承认只覆盖 path:line 类引用）。

## 4. 受影响面

| 项 | 内容 |
|---|---|
| 模块 | 新增 `scenarios/`；接入 `runtime/`、`graph/state.py`、`config.py` |
| 契约 | 新增配置项；`AuditRecord` 增加场景字段；不新增事件 |
| 数据 | 无迁移；profile 覆盖文件为可选外部 JSON |
| 前端 | P0 不需要新事件；后续可把场景加入 RunStarted 元数据 |
| 权限 | 不改变审批/沙箱；网络实验档必须显式选择，绝不自动命中 |

## 5. 安全与隐私

- profile 是**数据**，不是代码分支；字段只允许收紧或描述，不允许扩大工具白名单。
- 未知 profile、损坏的覆盖文件、非法字段一律回退 `general`，并记录来源与错误；
  不把“解析失败”变成“更宽权限”。
- `network_lab` 标为 `requires_explicit`，规则层永不自动选择；其网络策略另立
  ADR 与威胁模型条目（后续阶段）。
- 覆盖文件只允许修改内置 profile 的字段，不允许新增 id，避免拼写错误制造
  隐形的“新场景”。

## 6. 兼容与回滚

- 配置默认 `auto`；未命中时为 `general`，与当前行为等价。
- 回滚方式：清空 `AGENT_SCENARIO_PROFILE` / `AGENT_SCENARIO_CONFIG` 即恢复。
- 无数据迁移；覆盖文件删除后自动回到内置 profile。

## 7. 可观测性

- `AgentState`：`scenario`、`scenario_source`（`user|rule|fallback|invalid`）、
  `scenario_signals`。
- `AuditRecord`：`scenario`、`scenario_source`，写入 `run_start`。
- 评测 `TaskResult`：新增 `scenario`、`task_graph`、`worker_outcomes`
  （任务、依赖、阶段、状态、尝试次数、worker 摘要/超时/合并错误），
  用于解释长任务波动。
- 分析脚本：`scripts/analyze_long_trace.py` 对 baseline 做只读汇总与异常标记。

## 8. 验收标准

```text
Given 未配置 AGENT_SCENARIO_PROFILE
When  运行任一现有任务
Then  scenario=general、source=fallback，路径选择与预算与改动前一致。

Given AGENT_SCENARIO_PROFILE=enterprise
When  开始一次新 run
Then  scenario=enterprise、source=user，审计 run_start 记录来源；未知值回退 general。

Given 请求包含“PDF/论文/文献”等强信号
When  文件数不满足 script 上限
Then  规则解析为 research（source=rule），但不改变 direct/orchestrated 选择。

Given 请求包含“网络实验/抓包/iptables”
When  未显式指定 network_lab
Then  仍为 general，signals 中标记 explicit-only，绝不自动进入网络档。

Given 一次 long 评测
When  读取新 baseline
Then  tasks 行包含 scenario/task_graph/worker_outcomes，能定位 partial/failed 原因。
```

## 9. 替代方案与代价

| 方案 | 优点 | 代价 / 风险 | 为什么没选 |
|---|---|---|---|
| 纯 LLM 分类场景 | 语义覆盖好 | 多一次调用、结果不稳定、不可复现 | P0 不做；留作可选兜底 |
| 按目录结构自动判定 | 无需模型 | 需先 survey，direct 路径付固定成本；目录不可信 | 后续在 orchestrated 路径复用 survey |
| 用户每次手选 | 最可控 | 心智负担高，默认体验差 | 只作为最高优先级覆盖 |
| 为每个场景 fork 代码 | 差异彻底 | 维护成本爆炸，安全审查重复 | 禁止；差异只走数据与提示模块 |

## 10. 决策与后果（批准/实现后填）

- 最终选择：数据驱动 profile + 确定性解析 + 默认 general。
- 批准人 / 日期：项目作者 / 2026-12-02。
- 真实结果与预期差异：P0 完成后回填。
- 新增技术债：LLM 解析、验证适配器、网络档、语义 judge 分阶段落地。
- 关联 ADR：[ADR-0044](../adr/0044-scenario-profile-fail-safe-resolution.md)。

## 11. 任务分解与验证计划

| 任务 | 负责模块 | 验证方式 |
|---|---|---|
| 内置 profile 与确定性 resolver | `scenarios/` | `tests/unit/test_scenarios.py` |
| 配置与状态接入（行为不变） | `config.py`、`runtime/`、`graph/state.py` | 默认 run 快反馈测试 |
| 审计与评测 trace | `audit/models.py`、`tests/eval/harness.py` | `scripts/analyze_long_trace.py` |
| 验证适配器（P2） | `tools/verify_adapters/` | 各生态 fixture + 三态验证 |
| 网络实验档（P3） | `security/`、`sandbox/` | 默认拒绝 + 显式 allowlist 测试 |

## 12. P1 落地记录（2026-12-02）

- `agent run --scenario` / `--workflow` 显式覆盖；未知值启动前报错。
- profile 的 `min_files` 可覆盖编排规模阈值；只允许 direct 的场景强制 direct。
- 系统提示新增场景短模块：显式场景默认注入，规则命中需达到
  `AGENT_SCENARIO_PROMPT_MIN_CONFIDENCE`；`AGENT_SCENARIO_PROMPTS_ENABLED` 可整体关闭。
- `AGENT_SCENARIO_LLM_RESOLVE=true` 时，workflow 结构化调用可同时返回场景；
  只覆盖 `fallback` 来源，显式/规则结果优先。
- 写会话的 shell 变更通过宿主固定的 `git status --porcelain` 检测，
  记录 `shell_mutated_paths`；review 产生 `shell-mutation-unreviewed` 告警。
  仍未提供逐行快照审查，这条限制保留在 ARCHITECTURE §7。

## 13. P2 落地记录（2026-12-02）

- 验证探测拆为 `tools/verify_adapters/`：Cargo/Go/pytest/Jest/Vitest/
  Maven/Gradle/.NET/CMake/npm/make/TS 语法/Python 语法。
- 自动 verify 继续 `allow_manifest=False`：npm/pnpm/yarn/make 与仓库内
  wrapper 被跳过；系统固定命令可用。manifest 命令仍只走审批的 `run_tests`。
- 失败子集重跑扩展到 Jest/Vitest 的安全测试文件路径；其它适配器退回全量。
- 新增 Java/.NET 定点报错与 Node/Gradle/Maven/.NET/CTest 失败摘要解析。
- 仍不提供“自动 verify 允许 manifest”的开关；见 ADR-0045。

## 14. P3 落地记录（2026-12-02）

- 新增显式网络实验档 `AGENT_NET_PROFILE=lab`，必须配置
  `AGENT_NET_ALLOW_CIDRS`；只把 ping/curl/wget/dig/ss/ip show/traceroute
  等命令在 CIDR 内降到 L2，危险模式仍最先拦截。
- 只接受 IP 字面量；主机名、写文件选项（`curl -o/-O/-T`、`tcpdump -w` 等）
  一律回退原策略。抓包默认关闭。见 ADR-0046。
- 新增可选语义核对 `AGENT_ANSWER_JUDGE_ENABLED` 与严格证据模式
  `AGENT_ANSWER_STRICT_GROUNDING`；默认关闭，严格模式最多重写一次。
  证据只取本轮工具结果/编排交接，judge 失败退化为无结果。见 ADR-0047。
- 仍不宣称语义级零幻觉：judge 是降低风险的增强，不是保证。

## 15. P4 落地记录（2026-12-02）

- 新增 `scenario` 评测套件：企业计费、遗留折扣、工业联锁、脚本 CLI、
  测试边界、路由解析六类确定性任务；每个任务显式指定 scenario profile，
  含可见测试、隐藏测试与参考解。
- `runner.py --suite scenario --verify-seeds` 已验证 6 个任务种子均失败、
  参考解均通过；基线待首次真实模型运行后建立。
- 评测 trace 增加 `plan_kinds`、`write_expected`、`file_dirty`、
  `code_dirty`、`empty_step_nudged`、`budget_abort`；分析脚本可标出
  “计划要写但未写源码”和预算中止。
- mechanism 新增 `verification_coverage` 与 `worker_success_rate`。
- 长任务稳定性仍以 trace 归因为主；不通过放宽预算/降级验证来“提升”通过率。
