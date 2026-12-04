---
layer: L3
doc_id: skills
title: 技能包（管理员托管与只读分发）
owner: 项目作者
status: active
last_reviewed: 2026-11-20
review_cadence: 来源、存储拓扑、审批语义或分发方式变化时
---

# 技能包

> **实现状态**：**P1 控制面 + P2 消费面已落地**（Alembic 0022、管理员上传/
> 审批/激活/停用/软删、四眼审批、内容寻址仓库与 `index.json` 原子切换；
> A3 索引注入、`skill_read` L0 工具、损坏索引回退内置）。
> 设计见 [RFC-0012](rfc/0012-admin-managed-skill-packages.md) 与
> [ADR-0043](adr/0043-admin-managed-skill-packages.md)。

## 1. 定位

技能是**按需加载的方法/流程包**，由系统管理员统一上传与治理：

- 不是 `AGENTS.md` / `CLAUDE.md`：后者是每轮常驻的项目规则；
- 不是 `memory`：后者是跨会话事实；
- 不是 `knowledge/` / `library/`：后者是资料与检索，不是工作流；
- 不是 subagent：技能不拥有独立上下文与工具循环。

模型只看到技能**索引**（名称 + 一行说明 + 何时使用）；正文与参考文件由
只读工具 `skill_read` 按需读取。这就是“渐进披露”：索引常驻、正文按需。

## 2. 来源与优先级

| 优先级 | 来源 | 维护者 | 说明 |
|---|---|---|---|
| 高 | 管理员技能 | A2 owner/admin 上传、approver 审批 | 全局共享；可覆盖同名内置技能 |
| 低 | 内置技能 | 随 wheel 发布 | 包内 `skills/builtin/`；版本与代码一致 |

当前内置示例：`code-review`（代码审查流程 + `references/checklist.md`）。

- **没有用户自助导入，也没有工作区 `skills/` 发现**；
- 同名时管理员版本生效，旧版本保留可回滚；
- `AGENT_SKILLS_ENABLED=false` 时两层都不注入。

## 3. 拓扑与数据归属

```text
A1  /admin 管理端
      │ /api/admin/skills/*
A2  控制面（唯一写入者）
      │ MySQL：control_skills / control_skill_versions
      │ AGENT_SKILLS_REPO/
      │   <skill_id>/<sha256>/SKILL.md + references/ + manifest.json
      │   index.json                     # 临时文件 + rename 原子切换
A3  编排面（只读挂载）
      │ index.json → skills_index → system prompt
      │ skill_read → SKILL.md / references
A4  执行面
      └─ 不参与技能读取；包内 scripts 不执行
```

- MySQL **不存包字节**；只存版本、哈希、清单与审批状态；
- 技能仓库不在任何工作区内，不随工作区快照/回滚；
- A3 不连接 MySQL，只依赖 `index.json` 与仓库目录。

## 4. 存储布局

```text
AGENT_SKILLS_REPO/
  index.json
  pdf-report/
    9f2c.../                 # sha256，不可变
      SKILL.md
      manifest.json          # 文件哈希、清单、上传者、版本
      references/
      assets/
      scripts/               # 仅分发，绝不自动执行
```

`index.json` 只包含 `skill_id / name / version / sha256 / manifest`，
不包含正文。A2 写完后原子替换；A3 以 mtime/size 检测更新。

## 5. 包格式

```markdown
---
name: pdf-report
description: 生成带图表的中文 PDF 报告
when_to_use: 用户要求导出 PDF/DOCX 报告时
version: 1
references: [references/layout.md]
allowed_tools: [file_read, file_write, report_export]  # 仅提示，不授权
---
# 工作流
1. ...
```

规则：

- `SKILL.md` 必须在包根；`name` 与目录名一致；
- 版本不可变；同名版本不可重复上传；
- `allowed_tools` 只是写给模型看的建议；实际工具集仍由
  `tools/registry` 与 `approval_gate` 决定；
- 包内脚本只是文件，运行必须走 `shell_exec` / `run_tests` 与审批。

## 6. 生命周期与四眼审批

```text
上传(owner/admin) → pending
      │
      ├─ 批准(approver, 非上传者) → approved
      │        └─ 激活(owner/admin) → active（写 index.json）
      └─ 驳回(approver) → rejected

已激活 → 停用(owner/admin, 立即) → disabled
已激活 → 回滚：激活任一 approved 旧版本
已停用/激活 → 软删(owner/admin) → deleted（版本保留）
```

- **禁止自批**：`approved_by != uploaded_by`；复用
  `SelfApprovalError` 的语义；
- 只有 `approved` 版本能被激活；`pending` / `rejected` 一律拒绝；
- 停用是 kill switch，任何 admin 可立即执行，不要求四眼，但必须审计；
- 激活/回滚/停用/软删都记录 actor、时间、版本、sha256；
- 物理清理只允许维护工具 dry-run + `--confirm`，见
  [DATA_SAFETY.md](DATA_SAFETY.md)。

### 6.1 管理端页面

管理端独立 SPA（`/admin`）的“技能”页提供：

- owner/admin：上传 zip、激活、停用、软删；
- approver：查看待批版本并预览 `SKILL.md`，批准/驳回；
- 上传者看不到自己版本的批准按钮（后端仍会拒绝自批）；
- 所有角色可查看列表；auditor 只读。

前端隐藏入口不构成授权，真正的角色判定仍在 A2 的
`AdminDep` / `ApproverDep`。

## 7. A3 消费

1. `runtime` 在 run 启动时读取 `index.json`，生成 `skills_index`；
2. `compose_system_prompt` 注入索引（项目指令之后、动态段之前）；
3. `act` 与编排 worker 按请求/步骤/路径裁剪索引，超限截断；
4. `skill_read(name, resource="")` 是 **L0 只读工具**：
   - 只允许 `SKILL.md` 与 `references/` 下的文本类型；
   - 图片、脚本、二进制不进入上下文；
   - 结果走大小上限与 `security/secrets` 脱敏；
5. 索引缺失、无法解析或哈希不符：**只回退到内置技能，不扫描目录**，并告警；
6. 不新增图节点，不改变 `estimate_recursion_limit`。

## 8. 包校验

- 压缩 ≤ 5 MiB、解压 ≤ 20 MiB、文件数 ≤ 256、单文件 ≤ 2 MiB；
- 拒绝 `..`、绝对路径、反斜杠路径、symlink、加密条目、重复路径；
- 仅 UTF-8 文本与白名单扩展名；
- 私钥/token 模式扫描命中即拒绝；
- 计算 `sha256`；版本目录与文件只读。

## 9. 安全边界

- 新增信任边界是“管理员上传”。防线：角色校验 + CSRF + 四眼激活 +
  不可变版本 + 哈希校验 + 只读卷 + 审计；
- 技能不能授予工具权限，不能绕过审批，不能自动执行脚本；
- 仓库内容不再作为技能来源，提示注入面小于“用户/工作区导入”；
- 全局技能对所有用户可见，**不得在包内放密钥或租户敏感数据**；
- P3 可选 Ed25519 签名：A3 验签后才加载，抵御存储篡改；
- 详细威胁见 [THREAT_MODEL.md §5.14](THREAT_MODEL.md)。

## 10. 配置（P1/P2 已落地）

| 变量 | 默认 | 用途 |
|---|---|---|
| `AGENT_SKILLS_ENABLED` | false | 总开关（灰度） |
| `AGENT_SKILLS_REPO` | 空 | 共享只读卷路径 |
| `AGENT_SKILLS_REQUIRE_FOUR_EYES` | true | 激活必须非上传者批准 |
| `AGENT_SKILLS_MAX_PACKAGE_BYTES` | 5242880 | 单包压缩上限 |
| `AGENT_SKILLS_MAX_UNPACKED_BYTES` | 20971520 | 解压上限 |
| `AGENT_SKILLS_MAX_FILES` | 256 | 文件数上限 |
| `AGENT_SKILLS_MAX_FILE_BYTES` | 2097152 | 单文件解压上限 |
| `AGENT_SKILLS_MAX_SKILLS` | 32 | 注入索引条数上限 |
| `AGENT_SKILLS_INDEX_MAX_CHARS` | 4000 | 索引字符上限 |
| `AGENT_SKILLS_FILE_MAX_CHARS` | 16000 | 单次读取上限 |
| `AGENT_SKILLS_SIGNING_PUBLIC_KEY` | 空 | P3 验签公钥 |

配置进入 `config.py` 后必须重跑 `gen_contracts.py`；`skill_read` 必须在
`approve.py::tool_level` 登记为 L0，否则按 L3 fail-closed。

## 11. 运维

- A2 写、A3/A4 只读挂载同一卷；挂载参数使用 `ro`（或只读 ACL）；
- 备份必须同时覆盖 MySQL 元数据与 `AGENT_SKILLS_REPO`；
- 索引损坏/哈希不符时看 A3 日志与 `skill_index_errors` 类指标；
- 升级/回滚只切 `index.json`，不修改版本目录；
- 软删不会释放磁盘；需要时用维护工具按版本清理，先 dry-run。

## 12. 验收

| 编号 | 验收点 | 状态 |
|---|---|---|
| REQ-272 | 只有 owner/admin 能上传与激活；approver 才能批准 | implemented |
| REQ-273 | 上传者不能批准自己的版本 | implemented |
| REQ-274 | 未批准版本不能激活；激活是原子索引切换 | implemented |
| REQ-275 | 包校验拒绝路径穿越、symlink、超限与重复路径 | implemented |
| REQ-276 | A3 只注入索引；`skill_read` 按需读取正文 | implemented |
| REQ-277 | 停用立即从索引移除；软删保留版本与审计 | implemented |
| REQ-278 | 索引缺失/哈希不符时只用内置技能并告警 | implemented |

## 13. 相关文档

- [RFC-0012](rfc/0012-admin-managed-skill-packages.md) —— 需求、边界与落地阶段
- [ADR-0043](adr/0043-admin-managed-skill-packages.md) —— 决策与代价
- [DATA_SAFETY.md](DATA_SAFETY.md) —— 软删与保留期
- [THREAT_MODEL.md](THREAT_MODEL.md) —— 管理员供应链威胁
- [ARCHITECTURE.md](ARCHITECTURE.md) —— 分层与数据归属
- [glossary.md](glossary.md) —— 技能相关术语
