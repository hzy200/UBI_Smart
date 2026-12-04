---
layer: L2
doc_id: data-safety
title: 数据保留与删除禁令
owner: 项目作者
status: active
last_reviewed: 2026-11-20
review_cadence: 任何删除/清理/迁移/备份策略变动时
---

# 数据保留与删除禁令

本文件是**永久规则**，适用于控制面数据库、工作区文件、审计、记忆、
资料库、快照以及所有由 UBISmart 管理的数据。

## 1. 账号记录永久保留

- `control_users` 中的账号记录**永久保留**。
- 禁止对 `control_users` 执行 `DELETE`、`TRUNCATE`、`DROP TABLE`，
  也禁止通过删除/重建数据库来清空账号。
- 任何迁移、测试、清理脚本、管理命令都不得删除账号记录；需要禁用账号时
  使用 `status=disabled`，不要删除行。
- 会话、完整轨迹、工作区与 revision 记录同样**永久保留**：
  - 会话删除只写 `control_sessions.deleted=1`；
  - 工作区删除只写 `workspaces.status='deleted'`；
  - revision 清理只写 `workspace_revisions.status='pruned'`；
  - 四张表的 MySQL 触发器会拒绝任何物理 `DELETE`。
- 会话/轨迹/工作区均显式绑定 `owner`（登录用户名），列表按用户隔离。

## 2. 其他数据：删除必须先获得用户确认

除第 3 节的短期运行态回收外，**任何持久数据**的删除、清空、覆盖或重建，
都必须先向用户明确说明影响并获得确认。包括但不限于：

- 控制面：`control_sessions`、`control_runs`、`control_audit_index`、
  用量/配额、通知、分享、工作区与 revision 元数据、API token、Webhook、
  技能包版本与审批记录（`control_skills` / `control_skill_versions`）；
- 执行面：工作区文件、Git 对象、上传附件、快照、`AGENT_SKILLS_REPO`
  下的不可变技能版本目录；
- 记忆与资料库：`memory/`、`library/` 下的正文、chunk、向量；
- 审计：`.agent/audit/`、JSONL 哈希链。

技能包只做 tombstone：`control_skills.status=deleted` 且从 `index.json`
移除，但版本目录、哈希与审批记录保留。物理清理仅允许维护工具
dry-run + `--confirm`，且必须同时备份 MySQL 元数据与该仓库卷。

**没有任何用户提示时，不得执行删除。** 测试与自动化任务同样适用。

### 2.1 控制面写入确认

所有控制面数据库写入都必须落在一个 `WriteConfirmation` 上下文里：

- HTTP 请求由中间件建立确认；登录表单、管理按钮、发消息本身就是人工动作；
- 由请求派生的后台任务继承该确认；
- CLI 命令显式建立 `source="cli"` 的确认；
- 没有确认上下文的 DML/DDL 在 `enforce` 模式下直接抛
  `WriteNotConfirmed`；`audit` 模式只记录日志，用于上线前排查遗漏。

这不等同于逐条弹窗，而是保证每条写入都能追溯到一次人工动作；系统定时器、
启动任务或测试不能静默写入业务数据。

## 3. 允许的短期运行态回收

以下数据是安全运行态，不是用户业务数据，可以由既有机制在过期后回收：

- 过期认证会话（`SessionStore.purge_expired()`）；
- 过期配额预留（`purge_expired_reservations()`）；
- 一次性 OIDC state、MFA challenge、密码重置 token；
- 被上游明确判定失效的 Web Push 订阅（410/404）。

这些回收不得触碰 `control_users`，也不得顺带删除会话目录、用量或审计索引。

**持久业务数据不再自动清理**。以下操作只能由人显式执行：

- `python scripts/retention_control_db.py --dry-run` 预览；
  `--confirm` 才删除用量快照/认证事件/审计索引/超额通知；
- `python scripts/backup_control_db.py --keep N --prune --confirm`
  才轮换旧备份；
- 工作区 revision 只通过显式
  `POST /api/workspaces/{id}/revisions/prune` 清理。

备份定时器只备份，不轮换；启动路径不再清配额预留，也不再自动裁剪通知。

## 4. MySQL 测试隔离

`tests/integration/test_control_mysql.py` 会 `DROP` 目标库中的全部表，
因此：

- **必须**显式设置 `AGENT_TEST_MYSQL_URL`；未设置时测试直接跳过；
- 如果目标库与 `.env` 的 `AGENT_CONTROL_DB_URL` 是同一个数据库
  （后端/host/port/database 相同），测试拒绝执行；
- 应用业务库不得命名为测试库，也不得复用测试库连接。

事故记录（2026-11-07）：该测试曾回退到 `.env` 的控制面库，清空了
`control_users`，导致所有账号无法登录。回退逻辑已移除，并加上了同库拒绝。

## 5. 当前实例的初始账号

控制面库：`coding_agent`（租户 `default`）。

| 用户名 | 角色 | 用途 |
|---|---|---|
| `manager` | `owner` | 管理员 |
| `admin` | `member` | 普通用户 |

密码只以 scrypt 哈希保存在 `control_users`，**不在版本库或文档中记录明文**。
初始密码由部署者设置；首次登录后建议立即修改，并使用密码管理器保存。

数据库硬保护：

- 应用账号 `coding_agent_app` 没有 DDL/TRIGGER 权限；
- 迁移账号 `coding_agent_migrator` 只用于 `--migrate`，不用于日常运行；
- `control_users` 上的 `trg_control_users_no_delete` 触发器会拒绝任何
  `DELETE`（MySQL 错误 1644）；`TRUNCATE/DROP` 由应用账号无 DDL 权限挡住，
  migrator 属于受控 break-glass，必须人工使用。

创建账号的命令（密码在终端交互输入）：

```bash
agent admin create --username manager --role owner
# 后续账号通过 A2 的 /api/admin/users 创建
```

## 6. 删除前检查清单

1. 是否获得用户对**具体数据范围**的明确确认？
2. 是否已备份（`scripts/backup_control_db.py` 或对应文件快照）？
3. 是否确认目标不是 `coding_agent` 业务库，也不是 `control_users`？
4. 是否确认操作不会连带删除会话、用量、审计或工作区数据？
5. 是否在操作记录中写明范围、原因与恢复路径？
6. 是否先跑了 `--dry-run`，再用 `--confirm` 执行？

任何一项不确定，就停止并询问用户，不要“先删了再说”。
