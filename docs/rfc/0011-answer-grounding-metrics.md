---
layer: L2
doc_id: rfc-0011
title: 最终答复证据校验的可度量指标
owner: 项目作者
status: implemented
created: 2026-11-14
last_reviewed: 2026-11-14
review_cadence: 指标定义、状态生命周期或评测口径变化时
---

# RFC-0011：最终答复证据校验的可度量指标

> 把「答复里引用了本轮没见过的路径/任务」从只能肉眼看的文本提示，变成可聚合的
> 分子/分母指标。**先度量，不宣称幻觉率**；先把已有确定性检查的覆盖情况记下来，
> 再决定要不要动默认防护。

## 1. 目标

- 为每条正常收尾的答复产出三个可聚合数值：答复总数（分母）、引用总数、无证据引用数（分子）。
- 以 Prometheus counter/gauge 暴露，标签只取有界枚举，遵守 `platform/observability.py` 的高基数禁令。
- 计数与展示解耦：`grounding_note` 仍最多列 5 条，但指标统计**全量**无证据引用。
- 不改变任何答复文本、路由、审批与路径守卫语义；`pytest -m "not wsl and not llm"` 全绿。
- 给出一个可复现的口径，使后续「默认防护是否该开启」的 A/B 有基线可比较。

## 2. 非目标

- **不产出幻觉率**。`check_answer` 只检查 `path:line` / `test::case` / 任务 id 三类引用是否出现在
  本轮工具结果与编排交接里；它检测不到数值编造、跨文档语义归属错误、结论概述失真。
  指标不得命名为 `hallucination_rate`，不得对外表述为「准确率 / 幻觉率 / faithfulness」。
- 不做真人标注集、不训练或校准 LLM judge（ADR-0037 的 `require_human=True` 要求真人填标签）。
- 不修改 `AGENT_DOCUMENT_MATRIX_ENABLED` 等默认开关。ADR-0038 明确「默认关闭」是有意的
  成本权衡，是否开启必须另做固定任务集 A/B。
- 不改 `RunFinished` 事件字段、不加前端展示、不加配置项、不加告警阈值。
- 不引入直方图/分位数（当前可观测层刻意没有，见 `docs/OBSERVABILITY.md` §4）。
- 不覆盖异常/取消/挂起的运行：分母只统计走到 `RunFinished` 的正常收尾。

## 3. 背景与证据

2026-11-13 的系统评估给出的结论是「幻觉率无法量化」，具体缺口：

- 全库无 `hallucination_rate` / `faithfulness` / `groundedness` 指标实现或实测值，
  仅在 [RFC-0009](0009-deep-workflows-and-knowledge-artifacts.md) 中作为 P1-2 计划项出现。
- judge 标注集 24 条全为合成种子、150 条 `pending-human` 无标签，
  [ADR-0037](../adr/0037-judge-threshold-calibration.md) 的 `require_human=True` 拒绝未审核数据
  ⇒ 没有真人标注基线，任何百分比都无依据。
- [ADR-0038](../adr/0038-structured-document-matrix-and-attribution.md) 明确：
  `quote_verified_ratio` / `attribution_issues` 是过程指标，覆盖 100% 不等于结论正确，
  「引用 A 但结论其实属于 B」当前检测不到。
- [深层工作流评测](../archive/eval/DEEP_WORKFLOW_EVAL.md) 记录了可复现的无依据内容场景：
  模型自造证据路径（「文件」「文档」「文档内容#page=7」）、编造锚点（`outline=12`、
  `page=13-15`）、跨文档归属错配、10 篇时「只有 7 篇有正文」的错误概述，
  以及 50 条证据全在 `sources` 但答案无内联引用导致 judge `40 / supported=false`。
- 现有 `src/ubismart/graph/grounding.py` 是零模型成本的确定性检查：从工具调用、worker handoff、用户原话与 `stale_paths`
  收集「见过的路径/任务」，找不到证据的引用只在答复末尾追加提示、不删改原文，
  且 `check_answer` 以 `_MAX_REPORTED = 5` 截断。**它现在没有任何计数出口**，
  因此连「有多少答复被标注过」「标注了多少条」都无法回答。

结论：先给这个已有检查装上分子/分母，是成本最低、语义最诚实的一步；它衡量的是
**答复的形式可核验性**，不是事实正确率。

## 4. 受影响面

| 项 | 内容 |
|---|---|
| 模块 | `graph/grounding.py`、`graph/nodes/respond.py`、`graph/state.py`、`runtime/core.py`、`runtime/stream.py`、`platform/observability.py` |
| 契约 | **不改 L0 契约**：`events.py` / `config.py` / `approve.py` / `audit/models.py` 均不动 ⇒ 不触发 `scripts/gen_contracts.py` 重跑；批准后的「契约」由新增测试承担（见 `docs/rfc/README.md` 规则 3） |
| 数据 | 新增一个 per-run 状态键 `grounding_evidence`；无数据库迁移、无 JSONL 字段变更；旧 checkpoint 缺键按 0 处理 |
| 前端 | 无需改动；`RunFinished` 结构不变 |
| 权限 | 不触及审批、沙箱、路径守卫、密钥；不改变 fail-closed 分支 |

### 状态键与生命周期

`AgentState` 新增 `grounding_evidence: dict[str, int]`，形如 `{"total": 3, "unverified": 1}`：

- **写入者**：`respond` 节点（作为状态增量返回，符合 `graph/AGENTS.md`「节点只读状态、返回增量」）；
- **归零者**：runtime 每轮 fresh run 显式写入 `{}`，与 `context_trim` / `transient_retries`
  同属 per-run 语义；planner / advance / repair 一律不碰；
- 必须同步登记到 [`docs/WORKFLOW.md` §2.2](../WORKFLOW.md) 的状态生命周期表，
  以及 `src/ubismart/runtime/core.py` 的 per-run reset 字典（约 760 行起）。

## 5. 安全与隐私

- 对照 [`docs/THREAT_MODEL.md`](../THREAT_MODEL.md)：不新增资产、对手或攻击面；
  不修改审批语义、沙箱、路径守卫与密钥处理，因此不属于安全边界改动。
  但按 `docs/rfc/README.md` 规则 5，涉及质量/审计口径的 RFC 仍需人工批准记录。
- 指标标签只用 `outcome`（`clean` / `flagged`）与 `kind`（`verified` / `unverified`）
  两个有界枚举；**禁止**把 `thread_id`、文件路径、workspace、答复原文当标签或写进指标
  （`platform/observability.py` 文件头的高基数禁令）。
- `check_answer` 是纯正则、不调用模型、不访问文件系统、不外发；计数复用它的结果，
  不新增任何数据流出路径。
- `grounding_note` 的行为保持不变（只在末尾追加提示、不删改模型原文），
  因此不会改变用户可见内容，也不会改变任何既有的 fail-closed 判定。

## 6. 兼容与回滚

- 无配置开关、无数据迁移。旧 checkpoint 没有该键，读取统一用 `.get(...) or {}`，缺键视为 `{}`。
- 指标是进程内 counter/gauge，重启清零、多实例各自暴露（`docs/OBSERVABILITY.md` §4 已知边界）；
  长期趋势由部署侧 Prometheus 抓取承担，本 RFC 不承诺跨实例聚合。
- 回滚只需回退代码并移除 `_METRIC_SPEC` 中的三个条目；已抓取的历史指标不受影响。
  答复文本与路由不变，因此回滚本身不产生正确性风险，也不需要快照恢复。
- 对能力评测无影响：不改变模型输入/输出，饱和套件应仍为 0pp 差异。

## 7. 可观测性

新增三个指标（登记在 `platform/observability.py::_METRIC_SPEC`）：

| 指标 | 类型 | 标签 | 语义 |
|---|---|---|---|
| `agent_grounding_answers_total` | counter | `outcome=clean\|flagged` | 每条正常收尾的答复 +1；`flagged` 表示 `unverified > 0`。作为分母 |
| `agent_grounding_answer_refs_total` | counter | `kind=verified\|unverified` | 一次累加该轮全量引用条数（`inc(..., value=n)`），两类相加等于引用总数 |
| `agent_grounding_unverified_ratio` | gauge | 无 | 最近一轮 `unverified / total`；`total == 0` 时为 `0.0` |

口径与边界必须写进 [`docs/OBSERVABILITY.md`](../OBSERVABILITY.md)：

- `unverified_ratio` 是 **last-value gauge**，不是分布，不能当 p95 用；
- 计数只覆盖三类引用正则，未验证 ≠ 事实错误，已验证 ≠ 结论正确；
- `RunFailed` / 取消 / 挂起的运行不计入分母；
- **不设告警阈值**（与 `docs/ACCEPTANCE.md`「记录趋势，不设阈值」一致）。
  先积累基线，是否告警由后续真人标注集决定；本 RFC 不改
  `packaging/prometheus/ubismart-alerts.yml`。

失败定位：状态键 `grounding_evidence` 留在 checkpoint 里，可回答「这一轮算到哪一步」；
按会话追溯的审计字段属于阶段 2（见 §9、§10）。

## 8. 验收标准

批准后把下列锚点写入
[`docs/acceptance/acceptance-criteria.yaml`](../acceptance/acceptance-criteria.yaml)
（建议编号 `REQ-271`，当前最大 `REQ-270`），并链接到实装测试。

```text
Given 一轮答复引用 app/a.py:3（本轮工具结果里有该路径）与 src/missing.py:12（无证据）
When  respond 收尾、runtime 进入 _finish_events
Then  grounding_evidence = {"total": 2, "unverified": 1}；
      agent_grounding_answers_total{outcome="flagged"} +1；
      agent_grounding_answer_refs_total{kind="verified"} +1、{kind="unverified"} +1；
      agent_grounding_unverified_ratio = 0.5；
      答复仍带「未验证引用」提示且不删改原文

Given 答复有 8 条无证据引用（超过 _MAX_REPORTED = 5）
When  respond 收尾
Then  展示 note 仍只列 5 条，但 unverified 计数为 8、ratio 为 1.0
      （展示截断与计数解耦）

Given 同一 thread 开始新一轮 fresh run
When  runtime 构造初始状态
Then  grounding_evidence 被重置为 {}，不继承上一轮的计数

Given 答复不含任何路径/任务引用
When  respond 收尾
Then  total = 0、unverified = 0、ratio = 0.0、outcome = "clean"，且不追加提示

Given 一次运行以 RunFailed / 取消收尾
When  runtime 走异常路径
Then  三个指标都不增加（分母只统计正常收尾）
```

计划中的测试锚点（批准后才创建）：

- `tests/unit/test_grounding.py::test_answer_evidence_counts_all_unverified_refs_beyond_display_limit`
- `tests/unit/test_grounding.py::test_answer_evidence_counts_verified_refs`
- `tests/unit/test_nodes.py::test_respond_returns_grounding_evidence_increment`
- `tests/unit/test_runtime_stream.py::test_finish_events_records_grounding_metrics`
- `tests/unit/test_runtime_stream.py::test_fresh_run_resets_grounding_evidence`
- `tests/unit/test_observability.py::test_grounding_metrics_are_registered`

## 9. 替代方案与代价

| 方案 | 优点 | 代价 / 风险 | 为什么没选 |
|---|---|---|---|
| 给 `RunFinished` 加 `grounding_unverified` 字段 | 前端/评测可直接消费 | 改 `events.py` ⇒ 重跑 `gen_contracts.py`、同步前端 `events.generated.ts` 与契约文档；前端本无展示需求 | 本期只做度量，不动前端契约；留作阶段 2 |
| 给 `audit/models.py` 的 `run_end` 加两个字段 | 可按会话长期追溯 | `audit/models.py` 是 L0 权威源之一，必须重跑生成脚本并过 `--check-compat`；扩大契约面 | 阶段 2 单独评估，不与实时指标捆绑 |
| 在 `_finish_events` 里嗅探答复文本是否含「未验证引用：」 | 零状态改动 | 文案一改就失效；用户原文含同样文字会误计；拿不到引用总数，算不出比例 | 文本嗅探不可靠，否决 |
| 在 `graph/grounding.py` 里直接 `inc(...)` | 改动最小 | 违反 `graph/AGENTS.md`「节点只读状态、返回增量，不产事件/不写审计」；graph 层产生 I/O 副作用 | 分层红线，否决 |
| 默认开启 `AGENT_DOCUMENT_MATRIX_ENABLED` 与归属校验 | 看似直接增强防护 | ADR-0038 明确默认关闭是有意的成本权衡；未做固定任务集 A/B，可能重演 `CONTEXT_AB_REPORT.md` 的通过率回归 | 先有基线，再谈开启 |
| 用 LLM judge 给每条答复打 groundedness 分 | 能覆盖语义 | 额外模型成本、不可复现；ADR-0037 要求真人标注才能校准；10 篇场景已证明机械指标会漏语义错误 | 属于后续 RFC，需真人标注与额度授权 |

## 10. 决策与后果

- 最终选择：**阶段 1 = state 增量 + runtime 计数 + 三个进程内指标，不改任何 L0 契约文件**。
- 批准人 / 日期：项目作者 / 2026-11-14。
- 真实结果与预期差异：按设计落地；全量快反馈 **3851 passed / 2 skipped**，
  `gen_contracts.py --check` 9 个文件一致，未出现需要调整指标口径的偏差。
- 新增技术债（已登记到 [`../tech-debt.yaml`](../tech-debt.yaml)）：**TD-061**
  语义幻觉率仍未度量；`check_answer` 覆盖不到数值编造与跨文档归属；
  150 条 `pending-human` 标注队列仍需真人填写。
- 关联 ADR：[ADR-0041](../adr/0041-answer-grounding-metrics.md)。
- 阶段 2（**不在本 RFC 实现范围**）：`run_end` 审计字段 + 按会话聚合 + 真人标注集 +
  固定任务集 A/B 决定是否开启矩阵/归属校验；涉及 `audit/models.py` 时**必须重跑
  `python scripts/gen_contracts.py`** 并通过 CI 漂移检查。

## 11. 任务分解与验证计划

| 任务 | 负责模块 | 验证方式 |
|---|---|---|
| 抽出全量引用计数 `answer_evidence(answer, state) -> (total, unverified)`，与 `_MAX_REPORTED` 展示截断解耦；`grounding_note` 行为不变 | `src/ubismart/graph/grounding.py` | `tests/unit/test_grounding.py` 新增两条计数用例 + 既有用例全绿 |
| `_apply_deterministic_notes` 返回计数；三处 `return {...}` 状态增量带 `grounding_evidence` | `src/ubismart/graph/nodes/respond.py`（约 516 / 534 / 585 行） | `tests/unit/test_nodes_llm.py`；确认纯问答透传、扩写、正常生成三条路径都带上 |
| 新增 `AgentState.grounding_evidence`，登记 per-run 生命周期 | `src/ubismart/graph/state.py`、`src/ubismart/runtime/core.py`（约 760 行 reset 字典）、`docs/WORKFLOW.md §2.2` | `test_run_without_grounding_evidence_is_not_counted`；`docs/WORKFLOW.md` 表格同步 |
| 注册三个指标（标签有界枚举） | `src/ubismart/platform/observability.py::_METRIC_SPEC` | `tests/unit/test_observability.py`；`snapshot()` 可读 |
| `_finish_events` 读 `ctx.progress["grounding_evidence"]` 并 `inc` / `set_gauge` | `src/ubismart/runtime/stream.py`（约 201 行起，写 `RUN_END` 审计与 `yield RunFinished` 之前） | `test_finish_events_records_grounding_metrics`；异常路径不计数 |
| 文档同步：指标表与口径边界、RFC 索引、验收锚点、批准后 ADR | `docs/OBSERVABILITY.md`、`docs/rfc/README.md`、`docs/acceptance/acceptance-criteria.yaml`、`docs/adr/0041-*.md` | `python scripts/check_docs.py`；`pytest -m "not wsl and not llm"`；`ruff check src tests` |
| 确认 `test_graph_event_coverage.py` 的节点翻译断言不受影响 | `tests/unit/test_graph_event_coverage.py` | 该文件全绿（本 RFC 不新增图节点、不新增 `_update_events` 分支） |

> 实现阶段禁止顺手修改 `AGENT_DOCUMENT_MATRIX_ENABLED`、`grounding_note` 的展示文案、
> `_MAX_REPORTED` 的展示上限，以及任何 fail-closed 分支。
