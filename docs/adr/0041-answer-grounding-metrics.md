# ADR-0041：最终答复证据校验的可度量指标

- **Status**：accepted
- **Date**：2026-11-14
- **Deciders**：项目作者
- **Owner**：项目作者

## Context

2026-11-13 的系统评估结论是「幻觉率无法量化」：全库没有 `hallucination_rate` /
`faithfulness` / `groundedness` 的指标实现或实测值；judge 标注集 24 条全为合成种子、
150 条 `pending-human` 无标签，ADR-0037 的 `require_human=True` 拒绝未审核数据。

现有 `graph/grounding.py` 已经是一个零模型成本的确定性检查：从工具调用、worker handoff、
用户原话与 `stale_paths` 收集「见过的路径/任务」，找不到证据的引用只在答复末尾追加提示，
不删改原文。但它**没有任何计数出口**，因此无法回答「多少答复被标注过」「标注了多少条」。

ADR-0038 明确「引用 A 但结论属于 B」检测不到，「默认开启矩阵」也是有意关闭的成本权衡。
在这些限制下，先给已有检查装上分子/分母，是成本最低、语义最诚实的一步。

## Decision

采用「respond 返回状态增量 + runtime 收尾计数 + 三个进程内指标」，**不改任何 L0 契约文件**：

1. `graph/grounding.py::answer_evidence()` 做全量计数，与展示截断 `_MAX_REPORTED=5` 解耦；
   `grounding_note` 的文案与行为保持不变。
2. `AgentState.grounding_evidence` 是 per-run 键：respond 写入，runtime 每轮 fresh run 归零；
   `_update_events` 把它写入 `ctx.progress`，不产生事件。
3. `runtime/stream.py::_finish_events` 写三个指标：
   `agent_grounding_answers_total{outcome}`、
   `agent_grounding_answer_refs_total{kind}`、
   `agent_grounding_unverified_ratio`（last-value gauge）。

否决的备选方案：

- **给 `RunFinished` 加字段**：会触发 `scripts/gen_contracts.py` 重跑并同步前端生成文件，
  而前端本无展示需求；留到阶段 2。
- **给 `audit/models.py` 加字段**：能按会话长期追溯，但扩大 L0 契约面；阶段 2 单独评估。
- **在 `_finish_events` 嗅探「未验证引用：」文案**：文案一改就失效，用户原文含同样文字会误计，
  且拿不到引用总数、算不出比例。
- **在 graph 层直接 `inc()`**：违反 `graph/AGENTS.md`「节点只读状态、返回增量，不产事件/不写审计」。
- **直接默认开启 `AGENT_DOCUMENT_MATRIX_ENABLED`**：ADR-0038 明确是有意的成本权衡，
  且未做固定任务集 A/B，可能重演 `CONTEXT_AB_REPORT.md` 的通过率回归。
- **用 LLM judge 打 groundedness 分**：额外模型成本、不可复现，且必须先有真人标注才能校准。

## Consequences

### 好的

- 零模型成本、纯本地正则；不改变答复文本、路由、审批与路径守卫语义。
- 标签只有 `outcome`（2 值）与 `kind`（2 值），符合 `platform/observability.py` 的高基数禁令。
- 展示与计数解耦后，超过 5 条的答复不会在统计里被截断。
- 不触 L0 契约，`gen_contracts.py --check` 保持 9 个文件一致。

### 坏的 / 代价

- **只覆盖 `path:line` / `test::case` / 任务 id 三类引用，不是幻觉率**；
  数值编造、跨文档语义归属、概述失真都测不到。指标名刻意不含 `hallucination`。
- 进程内 counter/gauge：重启清零、多实例各自暴露，没有跨实例聚合与直方图/分位数。
- `agent_grounding_unverified_ratio` 是 last-value，不能当 p95 或趋势分布使用。
- 分母只覆盖正常收尾；`RunFailed` / 取消 / 旧 checkpoint 不参与，跨版本比较要注意口径。

### 中性 / 需要留意

- 新增一个 per-run 状态键，生命周期已登记到 `docs/WORKFLOW.md §2.2`。
- **不设告警阈值**：先积累基线，是否告警由真人标注集与后续 A/B 决定。
- 语义幻觉率仍是技术债（TD-061），不能用本指标替代。

## 复核

- **Verified by**：
  `pytest tests/unit/test_grounding.py tests/unit/test_runtime_stream.py tests/unit/test_observability.py`；
  `python scripts/gen_contracts.py --check`；`ruff check src tests`。
- **Revisit when**：需要按会话长期追溯（加 `audit/models.py` 字段）、
  真人标注集就绪、或要决定是否默认开启文档矩阵/归属校验时。
