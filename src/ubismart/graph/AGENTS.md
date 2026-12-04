<!-- owner: 项目作者 · last_reviewed: 2026-10-22 -->

# graph/ · 主图

`direct` 快速路径与编排路径的公共骨架。三个机制**正交**，靠纯函数条件边组合。

## 边界

- `routing/` 是**纯函数、无 I/O、无副作用**，可单独测（`tests/unit/test_routing.py`）。
  不要在里面加 I/O 或时间依赖——它要能逐分支断言。
- 节点**只读状态、返回状态增量**，不产事件、不写审计——那是 `runtime` 的职责。
  唯一例外：`scheduler` 用 custom stream 实时推送 worker 开始/结束。
- 节点不认识彼此。加一个机制不该改另外两个。

## 状态生命周期（最容易改错的地方）

字段分「每步」与「每轮」两类生命周期，**归零者写死在 `WORKFLOW.md §2.2`**：

| 字段 | 谁归零 |
|---|---|
| `tool_rounds` / `dirty` / `verification` / `retry` / `budget_exhausted` | planner / advance / repair |
| `replan_count` | 只由 planner 清零、replan 递增（**advance 不动它**） |
| `same_failure_count` / `last_failure_signature` | 只有 planner / advance 归零（repair/replan 不清，这是刻意的） |
| `approvals` | 用后即清（**安全属性**，不清会导致下一轮复用上一轮批准） |
| `run_status` / `recovery_notice` / `transient_retries` / `run_deadline_at` | runtime 每轮注入 |
| `run_dirty` / `file_dirty` / `code_dirty` / `require_code_write` / `write_expected` / `write_gate_nudged` | runtime 每轮归零；planner/replan 只保留不清。`file_dirty` 表示任意文件工具改动；`code_dirty` 只认代码/配置文件路径（写报告/文档不算）；`require_code_write` 在 ensure_write 补步期间拒绝非代码写入，code_dirty 变真后释放；shell 只置 `run_dirty`；`write_expected` 跨 replan 记住任务本来要写代码；`write_gate_nudged` 限制 `ensure_write` 只补一次 |
| `contract*` / `plan` / `plan_kinds` / `step_idx` / `loop_abort` / `verification` / `review` / `last_verification` / `retry` 等 per-run 语义状态 | runtime 每轮 fresh run 显式归零（checkpoint 会保留未被覆盖的键） |

`respond` 有两条确定性护栏：`file_dirty` 为假但计划多步时追加
“没有文件工具改动”；`run_dirty` 为真但整轮没有 `last_verification` 时
追加“有改动但未验证”。两者都不能只靠模型自觉。

收尾前的 `ensure_write` 只补一次实现步；它会重置 per-step 的
`budget_exhausted`/`tool_rounds`，但不动全局 token 与墙钟预算。

## 禁区

- `build.py::estimate_recursion_limit` 的公式覆盖 repair/replan/nudge/steering/
  orchestrator/任务扩展。**加节点必须同步公式**，否则正常任务被中断。
- `approve.py::tool_level` 未登记工具按 L3——**故意 fail-closed**，别加默认值。
- `plan_kinds` 与 `plan` 必须逐项对齐。

## 加节点/加边的顺序

`nodes/` 写节点 → `build.py` 接线 → `routing.py` 加边 → `runtime._stream` 翻译事件
→ 同步 `estimate_recursion_limit` → 补 `tests/unit/test_graph_event_coverage.py`。
