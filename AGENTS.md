<!-- owner: 项目作者 · last_reviewed: 2026-12-01 · review_cadence: 命令或边界变动时 -->
<!-- 用 HTML 注释而不是 front-matter：本文件会被注入 LLM 上下文，元数据要尽量不占 token -->

# AGENTS.md

面向 AI 的操作手册。**只写执行规则，不写叙事**；架构故事在 `docs/`。
本文件会被 `instructions.py` 自动发现并注入系统提示（最多 4 层、12 个文件、总量 24k 字符），
所以务必保持精简——每多写一行，都在挤占真正的任务上下文。

术语有歧义时以 [`docs/glossary.md`](docs/glossary.md) 为准。
契约类事实（事件/配置/工具等级/审计）以 [`docs/contracts/`](docs/contracts/index.md) 为准，
那里是代码生成的，不要相信任何手抄的副本。

---

## 1. 确切命令

先激活环境，否则 `agent` / `pytest` 都不在 PATH 上：

```bash
conda activate agent                 # Python 3.11；不要用 uv run / uvx 建临时 .venv
```

| 做什么 | 命令 |
|---|---|
| lint | `ruff check src tests` |
| 快反馈测试（单元+TUI+Web，无 WSL/无 Key） | `pytest -m "not wsl and not wsl_env and not llm"` |
| 全量测试（**含真实 WSL**） | `pytest -m "not llm"` |
| 只跑沙箱层 | `pytest -m wsl` |
| 冒烟 / 回归 / 增量 | `make smoke` · `make regression` · `python scripts/select_tests.py --exec` |
| 智能体级 E2E（真实 WSL + 模型，消耗额度） | `make agent-e2e` |
| 审计坏行修复（默认 dry-run） | `python scripts/repair_audit.py --dir <审计目录>` |
| 系统级 E2E（A2/A3/A4 全链路，需专用发行版与密钥） | `make system-e2e` |
| 执行后端契约 | `pytest -m execution -q` |
| MySQL 控制面契约（独立 test 库） | `AGENT_TEST_MYSQL_URL=... pytest -m mysql` |
| 覆盖率（与 CI 同口径） | `pytest -m "not wsl and not wsl_env and not llm" --cov --cov-report=term-missing --cov-report=json:coverage.json` |
| 承重模块覆盖率棘轮 | `python scripts/check_module_coverage.py --json coverage.json`（`--update` 只升不降） |
| 生成指标快照 | `python scripts/snapshot_metrics.py --coverage coverage.json --collect --write` |
| 分析 long 评测 trace | `python scripts/analyze_long_trace.py tests/eval/baseline_long.json` |
| 安全 lint 存量预算（棘轮） | `python scripts/check_lint_budget.py`（修完后加 `--update` 下调） |
| 宽泛异常捕获预算（棘轮） | `python scripts/check_broad_except_budget.py`（修完后加 `--update` 下调） |
| 沙箱层覆盖率门槛（需 WSL） | `python scripts/check_layer_coverage.py --json coverage.json` |
| Phase D 故障演练 | `python scripts/phase_d_smoke.py` |
| Phase F 迁移/回滚演练 | `python scripts/phase_f_drill.py` |
| Phase G WSL 环境冒烟 | `python scripts/phase_g_smoke.py` |
| Phase G 工作区 E2E（需专用发行版） | `python scripts/phase_g_e2e.py --source <项目目录>` |
| 控制面 MySQL 初始化（不安装 MySQL） | `python scripts/setup_control_mysql.py --dry-run` |
| 性能基线 | `python scripts/phase_f_bench.py` |
| 前端构建 / 类型检查 | `python scripts/build_frontend.py` |
| 生成前端发布包 | `python scripts/build_frontend_release.py --out dist/frontend` |
| 校验发布包 | `python scripts/check_frontend_release.py --dir dist/frontend/<version>` |
| 提交前一把梭 | `make check`（= lint + typecheck + version + 快反馈） |
| 环境自检（不需要 API Key） | `agent doctor` |
| 重生成 L0 契约 | `python scripts/gen_contracts.py` |
| 文档一致性检查 | `python scripts/check_docs.py` |
| 控制面保留期预览 / 清理（需确认） | `python scripts/retention_control_db.py --dry-run` · `--confirm` |
| 控制面备份轮换（需确认） | `python scripts/backup_control_db.py --keep 14 --prune --confirm` |

三条硬规矩：

1. **永远带 `-m`**。裸 `pytest` 会把 `llm` 标记用例（4 个文件 / 7 个用例）
   也跑掉，真的调用模型、真的计费。它们本意是"需要时手动跑"。
2. **改了 `events.py` / `config.py` / `approve.py` / `audit/models.py`
   必须重跑 `gen_contracts.py`**，否则 CI 的契约漂移检查会红。
3. 集成测试慢是 `wsl.exe` 进程启动开销，`pyproject.toml` 的 `addopts`
   已默认 `-n auto`，不要改成串行。

## 2. 目录结构与模块边界

```
src/ubismart/
  runtime/          唯一编排入口：core + event_map + stream + sessions/memory/audit_bridge
  runtime_snapshots.py  AgentRuntime 的快照/回滚/差异 mixin
  platform/         基础设施：paths / filelock / read_cache / request_context / concurrency / observability / tracing / secrets_store
  events.py         前端契约（领域事件）★ 改它要重生成契约
  agent_protocol.py A2↔A3 共享 DTO / 版本与能力协议
  protocol/         协议与文本：event_transport / sse_stream / messages / diffing / terminal_text
  workspace/        只读工作区浏览（A2/A3 共用）
  identity/         身份/租户：access / tenancy / provider_profiles / project_env / instructions
  session/          会话支撑：steering / session_brief / workspace_lock / recovery / tool_journal / costs / run_compare
  config.py         配置（构造函数参数 > .env > 环境变量 > 默认值）★
  graph/            主图：state / routing（纯函数）/ build / nodes/
  orchestrator/     独立 harness 子图：survey → plan → scheduler ⇄ steering → fan_in
  execution/        A4 执行契约：ExecutionService / backend / proxy ★
  sandbox/          执行安全层：wsl_exec / policy / pathguard / fs / snapshots / limits
  tools/            能力层：shell / files / git / deps / search / symbols / testrun / delegate
  control/          A2 控制面：schema / store / transport / 协议 / 迁移 / 备份
  servers/          A2/A3 入口与路由：agent_server / control_server / server
                    + agent_server_routes（lifecycle / workspace / workspace_import / state）
                    + models / support / agent_context
  web/routes/       A2 领域路由（system/providers/sessions/workspace/uploads/ops/snapshots/runs/desktop/compact）
  web/services.py   A2 会话目录 / Provider / Agent 代理服务
  web/streaming.py  运行事件流缓冲/重放；web/sse.py 帧原语
  web/dependencies.py 认证依赖；web/validation.py thread_id 校验
  agents/           explore / review 子智能体循环
  llm/              DeepSeek 客户端 · 提示词 · 上下文裁剪 · provider 路由
  memory/           checkpoint · 会话索引 · 长期记忆
  knowledge/        架构索引/简报/影响分析（RFC-0009，默认关闭）
  codeintel/        LSP 客户端 / Python 索引 / 符号检索
  host_broker/      A2L 宿主侧 broker：acceptor / attestation / consent / availability / lifecycle
  security/         网络出站与读取策略：netguard / read_policy
  library/          每用户跨工作区资料库：解析/切块/catalog/词法检索（RFC-0010）
  skills/           技能包消费端：索引注入 + skill_read（RFC-0012；默认关闭）
  control/skills.py 技能包控制面：上传/四眼审批/激活/软删（RFC-0012 P1，已落地）
  audit/            JSONL 审计 ★
  cli/ tui/ web/ desktop/  四种前端
```

分层与当前调用链：

```
A1 cli/tui/web static/desktop
        │ HTTP / SSE
A2 control_server + control/ + web/app 路由
        │ agent_protocol + event_transport
A3 agent_server + runtime + graph + orchestrator
        │ ExecutionService
A4 execution + tools + sandbox

workspace/ 是 A2/A3 共用的只读浏览；agent_protocol / event_transport 不依赖任一层。
runtime -> execution -> sandbox；tools -> sandbox
```

**前端（cli/tui/web/desktop）不得 import `tools/` 或 `sandbox/`**——这是安全属性，
不是代码风格。它保证任何界面都绕不过命令分级审批。

已知例外（P1 收敛，不要在别处扩散）：

- 同进程回退只在 `web/local_runtime.py` 中持有 `runtime`；`web/app.py`
  不再直接 import，拆分模式只走 HTTP 客户端；
- CLI 的沙箱探测已收窄到 `cli/platform.py`（doctor/sandbox-init 只读路径）；
  `cli/app.py` 不再直接 import `WslSandbox`，有 AST 测试锁定。
- 宿主内部执行（合并 / worktree / 补丁生成 / 仓库画像）只允许经
  `execution/host_ops.py::host_run` 的 kind 白名单，见 `docs/adr/0011-host-side-execution.md`；
  `orchestrator/` 不许直接 `sandbox.run`，有 AST 测试锁定。

A3 已不再依赖 `web/` 或 `control.agent_client`：`servers/agent_server.py` 使用
`agent_protocol`、`protocol.event_transport` 与 `workspace.browse`。

按子目录分层注入的模块级指令：`src/ubismart/{agents,audit,graph,llm,memory,orchestrator,sandbox,security,tools}/AGENTS.md`。

## 3. 禁区清单

**改下面任何一处之前，先说清为什么，并确认对应测试还在。** 这些是承重墙。

| 禁区 | 为什么 |
|---|---|
| `sandbox/policy.py` 的命令分级表与 `DANGER_PATTERNS` | 改它就是改安全边界。新增"看起来无害"的白名单词会直接放大攻击面 |
| `graph/nodes/approve.py::tool_level` | **未登记的新工具按 L3 处理是故意的 fail-closed**。不要为了"跑通"给未登记工具加默认值 |
| `graph/build.py::estimate_recursion_limit` | 公式改过三次才对；加节点必须同步公式，否则正常任务被中断 |
| `review_watermark` 的归零者只能是 `planner` | 不变量 19。改了会让每一步都重审前面所有步骤的改动 |
| `approvals` 用后即清 | 不变量 2。**这是安全属性不是清理**——不清空会导致下一轮复用上一轮的批准 |
| 自动 `verify` 的 `allow_manifest=False` | 放开会让"写一个恶意 Makefile"变成绕过审批的任意代码执行路径 |
| 前端 import `tools/` / `sandbox/` | 不变量 5，有 AST 测试 |
| `.agent/` 纳入版本控制 | 含审计、快照、checkpoint、记忆。`git_add` 拒绝暂存、`git_commit` 提交前检查，不要绕过 |
| 删除 `control_users` 账号记录 | **永久禁止**。禁用账号用 `status=disabled`，不要删行；误删会让所有人无法登录 |
| 未经用户确认删除持久数据 | 账号、会话、用量、审计、工作区、记忆、资料库等一律先说明影响并取得确认；测试/自动化任务同样适用 |
| 评测判定命令改成 `pytest` | 判定固定用 stdlib `unittest`。历史上沙箱无 pytest 时导致所有任务判失败，出现"看起来干净、实际没测"的假象 |
| `tests/eval` 的隐藏测试文件写进工作区 | 判定前由纯净副本覆盖回去，这是"判定不可被篡改"的来源 |

已知易踩的坑（都是真出过事的）：

- **不要"优化"掉 fail-closed 分支**。审批记录缺失、答复无法解析、`call_id` 空/重复、
  非交互环境——一律拒绝，不是"可恢复的路径"。
- **不要给 `plan`/`step_idx` 等状态加"顺手的"默认值**，它们的生命周期
  （每步 vs 每轮）在 `WORKFLOW.md §2.2` 有明确表格，谁来归零都写清楚了。
- **不要改写 `tests/eval` 里的种子**让它"看起来能过"。种子必须失败，参考解必须通过。

### 3.1 数据删除禁令（永久）

完整规则见 [`docs/DATA_SAFETY.md`](docs/DATA_SAFETY.md)。要点：

- `control_users` 中的账号记录**永久保留**，禁止 `DELETE` / `TRUNCATE` /
  `DROP TABLE` 或通过重建数据库清空。
- 会话 `control_sessions`、轨迹 `control_session_transcripts`、工作区
  `workspaces` 与 `workspace_revisions` 同样永久保留；删除只写
  tombstone / `status=deleted` / `status=pruned`，数据库触发器禁止 DELETE。
- 会话/轨迹/工作区以 `owner`（登录用户名）绑定用户；完整轨迹存
  `control_session_transcripts`，不再以审计目录 JSON 为主。
- 其他持久数据（会话目录、用量、配额、通知、分享、工作区、审计、记忆、
  资料库等）未经用户明确确认，禁止删除、清空或重建。
- 过期认证会话、过期配额预留、一次性 OIDC/MFA/密码重置 token 的过期
  回收属于安全运行态，不属于用户数据删除。
- 所有控制面写入必须有 `WriteConfirmation` 上下文；没有上下文的 DML/DDL
  在 enforce 模式下直接拒绝。HTTP 请求/CLI 动作即确认，后台任务继承。
- 持久数据清理必须 dry-run + `--confirm`：
  `scripts/retention_control_db.py`、`scripts/backup_control_db.py --prune --confirm`；
  工作区 revision 只走显式 prune 端点。
- MySQL 契约测试必须显式使用独立的 `AGENT_TEST_MYSQL_URL`，且不得与
  `AGENT_CONTROL_DB_URL` 同库；见 `tests/integration/test_control_mysql.py`。

## 4. 分支与提交

- 默认分支 `main`；直接在 `main` 上小步提交，或按需开短生命分支。
- 提交信息用 **Conventional Commits**：`feat:` / `fix:` / `docs:` / `chore:`，
  可选 scope，如 `fix(ci):` `feat(harness):` `chore(eval):`。
- **文档与代码同 PR**。改了行为却没改文档，CI 的契约检查与断链检查会拦。
- 不要提交 `.env`（密钥）、`.agent/`（审计/checkpoint/快照/artifact/记忆）、`.venv/`。

## 5. 工具使用

- **需要用到的**：`file_read` 读文件、`search_code`/`find_files` 检索、
  `symbol_search` 定位符号、`run_tests` 跑测试。它们返回结构化结果，
  比 `shell_exec` 拼 `grep` 可靠（且 `xargs` 之类不在 L0 白名单，会被降级为 L2）。
- **不要用的**：用 `shell_exec` 改文件（`sed -i` 等）。文件修改走 `file_write`/`file_edit`
  ——精确替换 + diff + 写前备份，可回滚。经 shell 的修改**不产生快照、不发 `FileChanged`**。
- L1 写工具需要 `--write`；L2/L3 会挂起等审批；**`-y` 只跳过 L2，L3 始终要人确认**。
- 写文件前先读。模型读过的文件若在写前被外部修改，`file_write`/`file_edit` 会拒绝覆盖。

## 6. 敏感数据

- 密钥只放 `.env`（已在 `.gitignore`）。**不要把真实 key 写进文档、测试或提交**。
- 审计、shell 输出、检索结果、文件内容在回灌模型前都会脱敏（`sk-*`、token、JWT、
  私钥块、`password=`、数据库连接串）。这是**模式匹配的 best-effort，不是完整 DLP**——
  不要因为"有脱敏"就去读凭据文件。
- 默认拒绝读取 `.env`、私钥/证书、`.npmrc`、`.netrc`、`.aws/**`、`.kube/**`、
  `credentials*.json`、`*.tfstate`。需要追加用 `AGENT_READ_DENY_GLOBS` /
  `AGENT_WRITE_DENY_GLOBS`，不要改默认列表本身。
- 每次 WSL 命令以 `env -i` 启动，宿主环境变量不会进入 Linux 子进程；
  `AGENT_SHELL_ENV_ALLOWLIST` 放行时，含 KEY/TOKEN/SECRET/PASSWORD 的名称始终忽略。
- LangSmith 追踪**只放标识与开关**，不放提示词或文件内容——追踪数据会离开本机。

## 7. 变更批准

- 安全相关改动（`sandbox/`、`approve.py`、审批语义、路径守卫）：对照
  `docs/ARCHITECTURE.md` 第 6 节不变量表与 `docs/THREAT_MODEL.md` 第 4 节防线分级逐条确认。
- 每个不变量都应有测试守着；动之前先看测试名字。
- 不确定时**先问**，不要猜。这个项目的默认值大多是"故意保守"，
  看起来像 bug 的地方，先查 ADR。

## 8. 文档地图

不知道该读什么，按这个顺序：

| 想… | 读 |
|---|---|
| 上手跑起来 | `README.md` → `docs/USAGE.md` |
| 查配置项 | `docs/contracts/config.md`（全量，生成） |
| 查工具/命令等级 | `docs/contracts/tools.yaml`（生成） |
| 查某个术语什么意思 | `docs/glossary.md` |
| 想知道"为什么这么做" | `docs/adr/`（决策记录，只增不改） |
| 想新增跨模块能力或改安全边界 | `docs/rfc/`（先写 RFC，再落 ADR、契约与验收锚点） |
| 想知道"哪里不许碰" | 本文件第 3 节 + `docs/THREAT_MODEL.md` |
| 想删除/清理任何数据 | 先读 `docs/DATA_SAFETY.md`；未获用户明确确认不得执行 |
| 改某个子系统 | 该目录下的 `AGENTS.md`，再看 `docs/ARCHITECTURE.md` |
| 改前端 / 桌面 GUI | `docs/FRONTEND.md` |
| 改 A2L / host 工作区 | `docs/HOST_BROKER.md` + `docs/THREAT_MODEL.md` |
| 改长文档/多文档阅读 | `docs/adr/0038-structured-document-matrix-and-attribution.md`；`docs/archive/plans/DOCUMENT_PIPELINE_PLAN.md` §12 是 2026-10-30 历史快照，行号需复核 |
| 提炼创新点 / novelty critic | `src/ubismart/knowledge/innovation.py` + `docs/adr/0040-innovation-extraction-and-novelty-critic.md` |
| 改资料库 / 向量检索 | `docs/LIBRARY.md` + `docs/rfc/0010-per-user-library.md` |
| 改技能包 / 管理员上传 | `docs/SKILLS.md` + `docs/rfc/0012-admin-managed-skill-packages.md` + `docs/adr/0043-admin-managed-skill-packages.md` |
| 跑论文评测 | `tests/eval/README.md` 的“论文联合阅读标尺” |
| 出问题了 | `docs/runbook.yaml` |
| 验收某条需求 | `docs/acceptance/acceptance-criteria.yaml` |

**不要**把 README 的配置表当事实源——它只是常用示例，不是全量清单；
配置以 `docs/contracts/config.md`、工具等级以 `docs/contracts/tools.yaml` 为准，
状态数字以 CI / `docs/COVERAGE.md` 的实测为准。
