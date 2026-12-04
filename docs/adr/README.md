---
layer: L2
doc_id: adr-index
title: 架构决策记录索引
owner: 项目作者
status: active
last_reviewed: 2026-12-02
review_cadence: 每次新增决策时
---

# 架构决策记录（ADR）

**AI 唯一读不到的东西。** 代码告诉你"现在是什么样"，ADR 告诉你"当时为什么这么选、
放弃了什么、代价是什么"。

## 规矩

1. **只增不改**。决策被推翻时新增一条，把旧条目标为
   `superseded by ADR-NNNN`。改写历史会让"为什么"彻底丢失。
2. **必须写代价**。只写好处的 ADR 等于没写，它会让后人以为这是个零成本的决定。
3. **不要让 AI 把代码现状概括成"我们采用 X"**。那样会丢掉备选方案与代价，
   只剩下结果——而 ADR 的价值恰恰在被放弃的那些选项里。
4. 数量控制在几十条量级。**超过五十条说明该重构了**，不是该继续加。
5. 模板：[`TEMPLATE.md`](TEMPLATE.md)。

## 索引

| # | 标题 | Status | 领域 |
|---|---|---|---|
| [0001](0001-model-outputs-intent-only.md) | 模型只输出意图，宿主代执行 | accepted | 安全 · 架构 |
| [0002](0002-bash-stdin-not-argv.md) | 命令经 stdin 传给 `bash -l -s`，不用 `-lc` + argv | accepted | 沙箱 · 偏离需求 |
| [0003](0003-dotenv-over-env.md) | 配置优先级刻意让 `.env` 高于环境变量 | accepted | 配置 · 偏离惯例 |
| [0004](0004-approval-decision-execution-split.md) | 审批决定与执行分离，执行集中在唯一咽喉 | accepted | 安全 · 架构 |
| [0005](0005-auto-verify-no-manifest.md) | 自动验证不执行 manifest 派生的命令 | accepted | 安全 · 验证 |
| [0006](0006-eval-judge-stdlib-unittest.md) | 评测判定固定用 stdlib unittest，不用 pytest | accepted | 评测 · 事故驱动 |
| [0007](0007-eval-fixture-deterministic-generator.md) | 长程评测仓库用确定性生成器，不用真实仓库 | accepted | 评测 · 偏离计划 |
| [0008](0008-memory-no-auto-distillation.md) | 长期记忆只做显式增删，不做 LLM 自动提炼 | accepted | 记忆 · 可审计性 |
| [0009](0009-desktop-gui-access-modes.md) | 桌面 GUI 复用本地 FastAPI，并引入三档会话访问模式 | accepted | GUI · 安全 · 权限 |
| [0010](0010-four-layer-phase-b-decisions.md) | 四层拆分的 Phase B 落地决策 | accepted | 架构 · 控制面 · 事件 · 前端 |
| [0011](0011-host-side-execution.md) | 宿主侧执行白名单（绕开工具层的确定性路径） | accepted | 安全 · 编排 · 合并 · worktree |
| [0012](0012-workspace-entity.md) | 工作区成为一等实体，路径只作运行时解析 | accepted | 架构 · 控制面 · 工作区 |
| [0013](0013-workspace-storage.md) | 工作区用本地 ext4 + 本地归档盘，Git 仅作版本层 | accepted | 存储 · 部署 · 工作区 |
| [0014](0014-event-fanout-not-consumer-group.md) | 多 A2 用 Streams 重放做扇出，不用 consumer group | accepted | 事件 · 多实例 |
| [0015](0015-host-capability-broker.md) | A2L 宿主能力代理与 host/sandbox 双工作区 | accepted | 架构 · 安全 · 工作区 · 客户端执行 |
| [0016](0016-frontend-backend-topology-and-runtime-config.md) | 前后端分离以同域反代起步，用运行时配置解耦基址 | accepted | 架构 · 部署 · 前端 |
| [0017](0017-auth-model-for-separated-deployment.md) | 认证模型按部署形态分三档 | accepted | 安全 · 认证 · 部署 |
| [0018](0018-desktop-bridge-boundary.md) | 桌面桥只绑定本地页面与本地 origin | accepted | 安全 · 桌面 · 前端 |
| [0019](0019-per-session-frontend-views.md) | 前端按会话隔离 SessionView 与 SSE，支持后台流与实时分屏 | accepted | 架构 · 前端 · 状态 · SSE |
| [0020](0020-frontend-release-artifact.md) | 前端发布产物与版本解耦 | accepted | 架构 · 部署 · 前端 |
| [0021](0021-enterprise-mysql-account-store.md) | 企业账号、额度与上游 Key 统一存 MySQL | accepted | 架构 · 数据库 · 安全 |
| [0022](0022-collaboration-boundary-and-substrate.md) | 协作开发止步于 sandbox 侧，host 侧只用 Git 交换代码 | proposed | 安全 · 协作 · 工作区 |
| [0023](0023-enterprise-identity-and-four-eyes.md) | OIDC + TOTP + 四眼审批放在 A2，A3 只消费布尔决策 | accepted | 安全 · 身份 · 审批 |
| [0024](0024-document-pipeline-on-orchestrator.md) | 文档/图像管线复用 orchestrator 动态任务图，解析放宿主 | accepted | 架构 · 编排 · 文档 · 图像 |
| [0025](0025-single-report-format-and-system-fonts.md) | 报告只产出一个格式，PDF 不附带字体 | accepted | 文档 · 交付 · 发布 |
| [0026](0026-incremental-implement-merge.md) | implement 补丁按连通分量增量合并 | accepted | 编排 · 合并 · 性能 |
| [0027](0027-sequential-write-waves.md) | implement 顺序写波次与 worktree 基线注入 | accepted | 编排 · 写路径 · 安全 |
| [0028](0028-orchestrated-fix-rounds.md) | verify 失败后的有界编排修复轮 | accepted | 编排 · 验证 · 修复 |
| [0029](0029-knowledge-artifacts.md) | 知识产物层：架构索引、简报与影响分析 | accepted | 架构 · 编排 · 成本 |
| [0030](0030-deep-document-flow.md) | 长文档全文覆盖、map-reduce 与证据写作 | accepted | 文档 · 长上下文 · 效果 |
| [0031](0031-interface-first-waves.md) | ChangeContract 与接口优先的顺序写波次 | accepted | 编排 · 跨模块 · 验证 |
| [0032](0032-dynamic-workflow-builder.md) | 复杂度信号驱动的动态图构建器 | accepted | 编排 · 工作流 · 路由 |
| [0033](0033-knowledge-vector-search.md) | 知识检索的向量/远程 embedding 适配 | accepted | 检索 · 隐私 · 成本 |
| [0034](0034-deep-workflow-evals.md) | 长文档与架构变更的效果评测 | accepted | 评测 · 长文档 · 架构 |
| [0035](0035-incremental-sampling-and-doc-judge.md) | 增量索引、多语言抽样与文档答案 judge | accepted | 索引 · 多语言 · 评测 |
| [0036](0036-callgraph-and-shared-cache.md) | 跨语言调用图与跨机器索引缓存 | accepted | 架构 · 索引 · 影响分析 |
| [0037](0037-judge-threshold-calibration.md) | 文档 judge 阈值校准 | accepted | 评测 · 文档 · 校准 |
| [0038](0038-structured-document-matrix-and-attribution.md) | 结构化文档矩阵、分层归并与跨文档归属校验 | accepted | 文档 · 长上下文 · 评测 |
| [0039](0039-per-user-library.md) | 资料库放服务器执行面，按用户跨工作区隔离 | accepted | 架构 · 存储 · 安全 · 检索 |
| [0040](0040-innovation-extraction-and-novelty-critic.md) | 创新点提炼与 novelty critic | accepted | 文档 · 创新 · 评测 |
| [0041](0041-answer-grounding-metrics.md) | 最终答复证据校验的可度量指标 | accepted | 可观测性 · 质量 · 状态 |
| [0042](0042-sandbox-memory-limit-default-off.md) | 沙箱内存上限默认关闭 | accepted | 沙箱 · 资源 · 取舍 |
| [0043](0043-admin-managed-skill-packages.md) | 技能包由管理员集中托管，经四眼审批后只读分发 | accepted | 安全 · 技能 · 供应链 |
| [0044](0044-scenario-profile-fail-safe-resolution.md) | 场景画像采用确定性与 fail-safe 解析 | accepted | 场景 · 配置 · 可复现 |
| [0045](0045-verification-adapters-and-manifest-policy.md) | 验证命令按生态适配，manifest 命令仍只走审批 | accepted | 验证 · 多生态 · 安全 |
| [0046](0046-explicit-network-lab-profile.md) | 网络实验档必须显式开启并按 CIDR 收紧 | accepted | 网络 · 安全 · 实验 |
| [0047](0047-optional-answer-judge-and-strict-grounding.md) | 最终答复的可选语义核对与严格证据模式 | accepted | 质量 · 幻觉 · 成本 |

## 待补录候选

下面这些在现有文档里已有素材，但还没整理成 ADR。按价值排序：

- 编排采用「独立子图 + 事件驱动 DAG」而非「在主图里塞 orchestrator 逻辑」（`HARNESS.md §15`）
- 并发写采用「worktree 隔离 + 顺序 patch 合并」而非「文件锁 + 就地写」（`HARNESS.md §8`）
- 上下文裁剪用「字符 + 估算 token 双预算」而不引入 tokenizer（`WORKFLOW.md §2.9 W4`）
- 命令分级用「词法 best-effort + 可选 bwrap」而非「默认内核级隔离」（`THREAT_MODEL.md §5`）
- 审计与 checkpoint 落宿主侧而非工作区（`THREAT_MODEL.md §1`）
- 干预只在节点边界生效、cancel 是协作式的（`HARNESS.md §10.3`）

## 相关

- [`../glossary.md`](../glossary.md) —— 统一语言词汇表（术语歧义是 AI 出错的头号来源）
- [`../THREAT_MODEL.md`](../THREAT_MODEL.md) —— 安全边界与防线分级
- [`../tech-debt.yaml`](../tech-debt.yaml) —— 已知缺陷与临时方案
- [`../postmortem/`](../postmortem/) —— 事故复盘（反例教材）
