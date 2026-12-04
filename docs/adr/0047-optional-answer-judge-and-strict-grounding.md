# ADR-0047：最终答复的可选语义核对与严格证据模式

- **Status**：accepted
- **Date**：2026-12-02
- **Deciders**：项目作者
- **Owner**：项目作者

## Context

现有 grounding 只检查 `path:line` 与任务 id 是否在本轮证据里出现，属于确定性、
零模型成本的检查。它覆盖不到“引用了一个真实文件，但结论与证据不符”这类语义
幻觉（ADR-0041 已承认）。

候选方案：

1. **默认开启 LLM judge**：覆盖更广，但每次收尾多一次调用，且 judge 本身可能
   出错/漂移。
2. **严格模式直接阻断答复**：安全，但会破坏正常问答，且没有修订机会。
3. **默认关闭的可选 judge + 一次性严格重写**：由用户显式开启；judge 失败退化
   为“没有核对结果”；严格模式最多重写一次。

## Decision

选择方案 3：

- `AGENT_ANSWER_JUDGE_ENABLED=true` 时，收尾对最终答复做一次结构化核对，
  证据来源仅限本轮 ToolMessage、编排交接与 worker brief，总字符数有上限。
- judge 只列出“缺少证据支持的断言”，以系统提示追加到答复；不删改原文。
- `AGENT_ANSWER_STRICT_GROUNDING=true` 时，若确定性检查发现无证据引用，
  调用一次模型重写；只重写一次，失败保留原答复。
- 两者默认关闭；关闭时收尾行为与原先完全一致。
- judge/重写不新增节点，不改变 `estimate_recursion_limit`；成本记入正常 usage。

## Consequences

### 好的

- 语义级核对可按场景/部署显式开启，默认零额外成本。
- 严格模式给模型一次修正机会，而不是只追加警告。
- judge 异常不会拖垮收尾；审计/usage 仍按正常路径记录。

### 坏的 / 代价

- judge 是模型，可能误报或漏报；它只能降低风险，不能提供保证。
- 严格重写多一次调用，长答复可能变慢/变贵；不保证重写后一定更好。
- 证据摘要只取本轮工具结果，若答案依赖用户原话或外部知识，judge 可能误判。

### 中性 / 需要留意

- 严格重写仍是“最多一次”；连续失败不会循环。
- 与确定性 grounding 叠加：先重写，再追加确定性未验证提示与 judge 提示。

## 复核

- **Verified by**：
  - `pytest -m "not wsl and not wsl_env and not llm" tests/unit/test_answer_checks.py`
  - `pytest -m "not wsl and not wsl_env and not llm" tests/unit/test_nodes_llm.py`
- **Revisit when**：
  - 需要 claim 级归因或引用强制；
  - judge 的误报率在评测中不可接受；
  - 决定默认开启任一开关（必须先补评测基线与成本核算）。
