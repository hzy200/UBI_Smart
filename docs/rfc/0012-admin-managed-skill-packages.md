---
layer: L2
doc_id: rfc-0012
title: 管理员托管技能包（中心化上传、四眼审批与只读分发）
owner: 项目作者
status: accepted
created: 2026-11-20
last_reviewed: 2026-11-20
review_cadence: 技能包来源、存储拓扑、审批语义或分发方式变化时
---

# RFC-0012：管理员托管技能包

> 让系统管理员在 A2 控制面统一上传、审批、激活与回滚技能包；A3 只读消费。
> 不提供用户自助导入，也不从工作区仓库发现技能。

## 1. 目标

- 技能包是**控制面资产**：只有 owner/admin 能上传，只有 approver 能批准，
  激活、停用、软删与回滚都留下可追溯记录。
- 内置技能随版本发布；管理员技能覆盖同名内置技能，可回滚到任一已批准版本。
- 分发使用**共享只读卷**：A2 是唯一写入者，A3/A4 只读挂载。
- A3 只把技能**索引**注入提示词；正文由只读工具按需读取（渐进披露）。
- 技能不能成为第二条执行路径：包内脚本只是文件，运行仍走现有工具与审批。
- 删除只做 tombstone；版本与审计保留，符合 `docs/DATA_SAFETY.md`。

## 2. 非目标

- 用户自助上传/导入技能包；按会话或按用户私有技能；
- 从工作区 `skills/`、仓库内容或 `.agent/` 发现技能；
- 技能自带脚本执行器、安装器或自动运行命令；
- v1 的租户级技能隔离（表结构预留 `tenant`，默认空 = 全局）；
- LLM 自动生成/改写技能包；
- v1 的签名强制（列为 P3 可选增强）。

## 3. 背景与证据

现有四类“给模型的知识”已经分工明确：

- `AGENTS.md` / `CLAUDE.md`：项目常驻规则，每轮注入；
- `memory`：跨会话事实；
- `knowledge/`：run 级知识产物；
- `library/`：每用户跨工作区资料库，只读检索。

它们都不适合承载“可复用的方法/流程包”：常驻指令会挤占上下文，资料库是
参考资料而不是工作流。技能需要独立生命周期、独立版本与独立审批。

A2 已经具备管理员账号、角色、四眼审批（`RFC-0004` / `ADR-0023`）与
`WriteConfirmation` 写入守卫；`library` 已经验证了“A2 存元数据、A4/服务端
存正文”的归属模型。技能包可以沿用同一套模式，而不是把内容塞进 MySQL。

## 4. 决策摘要

| 决策 | 结论 |
|---|---|
| 来源 | 内置（随包发布）+ 管理员托管；**无用户/工作区来源** |
| 存储 | MySQL 只存元数据；包字节在 `AGENT_SKILLS_REPO` 共享只读卷，内容寻址、不可变 |
| 版本 | 每次上传生成不可变版本；`index.json` 原子切换当前激活版本 |
| 审批 | 上传与批准分离；**激活前必须有非上传者的 approver 批准**（四眼） |
| 分发 | A2 写、A3/A4 只读挂载；v1 不做 HTTP 同步 |
| 消费 | 只注入索引；`skill_read` L0 只读工具按需读正文与 references |
| 删除 | 软删；版本保留；物理清理走 dry-run + `--confirm` 的维护工具 |

## 5. 架构与数据归属

```text
A1  /admin 静态 SPA
      │ /api/admin/skills/*（AdminDep / ApproverDep）
A2  控制面
      │ MySQL：control_skills / control_skill_versions
      │ 文件：AGENT_SKILLS_REPO（唯一写入者）
      │       <skill_id>/<sha256>/... + index.json（临时文件 + rename）
A3  编排面（只读挂载）
      │ 读取 index.json → skills_index → 提示词
      │ skill_read 读取 SKILL.md / references
A4  执行面
      └─ 不参与技能读取；包内 scripts 仍只能经 shell_exec/run_tests + 审批执行
```

- MySQL **不存包字节**，只存版本、哈希、清单与审批状态；
- 技能仓库不在任何工作区内，不随工作区快照/回滚；
- `AGENT_SKILLS_REPO` 在 A2 上可写，在 A3/A4 上只读挂载；
- A3 不连接 MySQL，只依赖 `index.json` 与仓库目录。

## 6. 数据模型（计划）

```text
control_skills
  skill_id            PK
  name                唯一；[a-z0-9][a-z0-9_-]{0,63}
  description         一行描述
  status              active | disabled | deleted
  current_version     当前激活版本；disabled/deleted 时为空
  scope               global（v1）；预留 tenant
  created_by / created_at / updated_at

control_skill_versions
  (skill_id, version) PK
  sha256              包内容哈希，内容寻址
  size_bytes / unpacked_size / file_count
  manifest_json       解析后的清单
  storage_key         <skill_id>/<sha256>
  uploaded_by / uploaded_at
  approval_status     pending | approved | rejected
  approved_by / approved_at / reject_reason
  state               inactive | active | superseded
  activated_at / superseded_at
```

约束：

- 版本不可变；同名版本不可重复上传；
- `state=active` 最多一个，且必须 `approval_status=approved`；
- 版本行与包目录**不物理删除**；`control_skills.status=deleted` 只写 tombstone。

## 7. 上传、审批与激活流程

1. **上传**（owner/admin）：上传 `skill.zip`，校验后写入
   `<repo>/<skill_id>/<sha256>/`，插入 `pending` 版本；此时 A3 看不到它。
2. **审阅**（approver）：管理端可查看清单、文件列表与正文预览；
   做出 `approved` / `rejected` 决定并填写理由。
3. **激活**（owner/admin）：只允许激活 `approved` 版本；A2 先写
   `index.json` 临时文件，再原子 rename，最后更新 `current_version` 与
   `state`。旧版本标记 `superseded`，目录保留。
4. **停用**（owner/admin）：立即从 `index.json` 移除并置
   `control_skills.status=disabled`；这是 kill switch，不要求四眼，但必须审计。
5. **回滚**：重新激活任一 `approved` 历史版本（同样走激活路径）。
6. **软删**（owner/admin）：`status=deleted`，从索引移除；版本与记录保留。

失败语义：

- 包写入成功但 DB 写入失败 → 目录成为孤儿，由维护脚本按 `sha256` 清理；
- DB 成功但索引写入失败 → 激活失败，`current_version` 不变；
- A3 读到无法解析或哈希不符的索引 → **不回退到目录扫描**，只使用内置技能，
  并记录告警。

## 8. 四眼审批

- 角色：owner/admin 上传、激活、停用、软删；approver 批准/驳回。
- **禁止自批**：`approved_by` 不得等于 `uploaded_by`；复用现有
  `SelfApprovalError` 语义。
- 激活前必须 `approval_status=approved`；`pending` / `rejected` 一律拒绝。
- 停用是安全动作，任何 admin 可立即执行，不等待第二人。
- 审批决定记录 actor、时间、理由；进入管理审计。
- `AGENT_SKILLS_REQUIRE_FOUR_EYES` 默认 true；仅 local 单机开发可显式关闭，
  关闭时 `agent doctor` 必须给出 WARN。

## 9. 分发

- **v1：共享只读卷**（已确认）。A2 与 A3/A4 挂载同一个
  `AGENT_SKILLS_REPO`；A2 可写，A3/A4 `ro` 挂载。
- `index.json` 只包含 `skill_id / name / version / sha256 / manifest`，
  不包含正文；A3 通过 mtime/size 检测更新。
- A3 读取 `SKILL.md` 时校验 `sha256`（版本目录内另存 `manifest.json`，
  含每个文件的哈希），哈希不符拒绝该技能并告警。
- 多主机无共享卷时再引入内部同步接口（`/v1/skills/index|{id}/{version}`，
  Bearer 内部 token + 哈希校验）；v1 不实现。
- Standalone/CLI 无 A2 时只使用内置技能；管理员可用同一服务层的本地命令
  管理本地仓库（仍不是用户自助导入）。

## 10. A3 消费与提示词预算

- `runtime/_gather_run_inputs` 读取索引，写入 `skills_index`；
- `compose_system_prompt` 新增 `skills_index` 段落，放在项目指令之后、
  动态段之前，维持稳定前缀；
- `act` 与编排 worker 按请求/步骤/路径裁剪索引，条数与字符数有上限；
- `skill_read(name, resource="")` 是 **L0 只读工具**，只允许
  `SKILL.md` 与 `references/` 下的文本类型；图片/脚本/二进制不进入上下文；
- 不在 v1 新增领域事件；`skill_read` 走现有 `ToolCallFinished` 与审计。

## 11. 包格式与校验

```text
SKILL.md                # 必需；frontmatter + 正文
references/*.md|txt|json|yaml
assets/*                # 仅随包分发，不注入上下文
scripts/*               # 仅随包分发，绝不自动执行
manifest.json           # 由 A2 生成，记录文件哈希
```

frontmatter 字段：`name`、`description`、`when_to_use`、`version`、
`references`（可选）、`allowed_tools`（仅提示，不授权）。

校验：

- 单包压缩 ≤ 5 MiB、解压 ≤ 20 MiB、文件数 ≤ 256、单文件 ≤ 2 MiB；
- 拒绝 `..`、绝对路径、反斜杠路径、symlink、加密条目、重复路径；
- 仅 UTF-8 文本与白名单扩展名；
- 私钥/token 模式扫描命中即拒绝；
- 计算 `sha256`，版本目录只读。

## 12. 安全与威胁

新增的信任边界是**管理员上传**本身： compromised admin 可以下发任意提示词。
防线：

1. 角色校验 + CSRF + 上传限额（沿用 A2 管理员面）；
2. 四眼激活，禁止自批；
3. 不可变、内容寻址、哈希校验；共享卷只读；
4. 弃用/软删、版本保留、审计可追溯；
5. 包内脚本不执行，不新增执行路径，不授予 L2/L3；
6. 仓库内容不再作为技能来源，提示注入面小于“用户/工作区导入”方案；
7. （P3 可选）Ed25519 签名，A3 验签后加载，抵御存储篡改。

残余风险：管理员与审批人合谋仍可下发恶意流程；技能正文仍可能影响模型行为；
全局技能对所有用户可见，不得在包内放密钥或租户敏感数据。

## 13. 数据安全与保留

- 版本目录与 `control_skill_versions` 永不做 `DELETE` / `TRUNCATE`；
- 软删只写 `status=deleted`；物理清理仅允许维护工具
  `skills_retention.py --dry-run` 预览、`--confirm` 执行；
- 备份必须同时覆盖 MySQL 元数据与 `AGENT_SKILLS_REPO`；
- 审计记录上传者、审批人、激活/停用/回滚与哈希。

## 14. 可观测性与审计（计划）

- 日志：上传/审批/激活/停用/软删，带 `skill_id`、`version`、`sha256`、actor；
- 指标（落地时登记）：`skill_versions_total{state}`、
  `skill_activation_total{outcome}`、`skill_read_total{skill,outcome}`、
  `skill_index_errors_total{reason}`；
- A3 索引解析失败、哈希不符、技能缺失都必须可见，不能静默回退。

## 15. 契约与配置（计划）

```text
AGENT_SKILLS_ENABLED                默认 false（灰度）
AGENT_SKILLS_REPO                   共享只读卷路径
AGENT_SKILLS_REQUIRE_FOUR_EYES      默认 true
AGENT_SKILLS_MAX_PACKAGE_BYTES      默认 5242880
AGENT_SKILLS_MAX_UNPACKED_BYTES     默认 20971520
AGENT_SKILLS_MAX_FILES              默认 256
AGENT_SKILLS_MAX_SKILLS             默认 32
AGENT_SKILLS_INDEX_MAX_CHARS        默认 4000
AGENT_SKILLS_FILE_MAX_CHARS         默认 16000
AGENT_SKILLS_SIGNING_PUBLIC_KEY     空 = 不验签（P3）
```

- 新配置进入 `config.py` 后重跑 `gen_contracts.py`，生成
  `docs/contracts/config.md` / `config.json`；
- `skill_read` 必须在 `approve.py::tool_level` 登记为 L0，否则默认 L3；
- 工具等级变更进入 `docs/contracts/tools.yaml`；
- 迁移号从当前 head 递增（计划 `0022`）。

## 16. 验收锚点（planned）

| 编号 | 验收点 |
|---|---|
| REQ-272 | 只有 owner/admin 能上传与激活；approver 才能批准 |
| REQ-273 | 上传者不能批准自己的版本（四眼） |
| REQ-274 | 未批准版本不能激活；激活是原子索引切换 |
| REQ-275 | 包校验拒绝路径穿越、symlink、超限与重复路径 |
| REQ-276 | A3 只注入索引；`skill_read` 按需读取正文 |
| REQ-277 | 停用立即从索引移除；软删保留版本与审计 |
| REQ-278 | 索引缺失/哈希不符时只用内置技能并告警 |

实现后把上表补成 `docs/acceptance/acceptance-criteria.yaml` 的可运行测试。

## 17. 替代方案与否决理由

1. **用户自助导入**：需要逐用户信任模型、配额与隔离，且与“管理员统一治理”
   目标冲突；已由需求排除。
2. **工作区 `skills/` 发现**：仓库内容不可信，会成为提示注入入口；与
   `trust_repo_instructions` 的威胁模型重复。
3. **MySQL 存包字节**：违反“MySQL 只存索引、不存文件内容”的数据归属。
4. **技能自带执行器**：制造绕过审批的第二条执行路径，违反不变量 5 / 27。
5. **整篇技能常驻提示词**：上下文成本不可控；改为索引 + 按需读取。
6. **每个技能一个 subagent 或图节点**：成本/复杂度不匹配；技能是方法说明。

## 18. 风险与未决项

- 无共享卷的多主机部署需要 P3 的内部同步接口；
- 租户级技能（按组织隔离）不在 v1，表结构预留 `tenant`；
- 签名是否强制、审批是否引入时限/过期，留给 P3 根据部署要求决定；
- 管理端审批 UI 的信息充分性（文件预览、差异、哈希）需要在前端验收中覆盖。

## 19. 落地阶段

1. **P0 文档与契约**：本 RFC、ADR-0043、`docs/SKILLS.md`、术语与验收锚点；
2. **P1 控制面**：迁移、仓库服务、管理员 API、上传校验、四眼激活、审计；
3. **P2 消费面**：A3 索引注入、`skill_read`、提示词预算、单测；
4. **P3 企业增强**：管理端页面、签名、多主机同步、指标/E2E；
5. **P4 可选**：租户级技能、保留期清理、对象存储适配。

## 20. 实现进度

- 2026-11-20：**P1 控制面落地**——Alembic `0022_admin_skills`、
  `control/skills.py` + `control/skill_repo.py`、管理员上传/预览/审批/激活/
  停用/软删 API、四眼审批（禁止自批）、内容寻址仓库与 `index.json` 原子切换；
  验收项 REQ-272–275、277 转为 implemented。
- 2026-11-20：**P2 消费面落地**——`skills/` 索引（内置 + 管理员合并、
  预算裁剪、损坏索引回退）、`skill_read` L0 工具、主图/worker 提示词注入；
  REQ-276、278 转为 implemented。
- 2026-11-20：**P3 管理端页面落地**——`/admin` 技能页支持上传、预览、
  四眼批准、激活、停用与软删；按角色隐藏入口，后端仍做授权判定。
- 待办：P3 的 Ed25519 验签与多主机同步（REQ-279 仍为 partial，Playwright E2E 待补）。
