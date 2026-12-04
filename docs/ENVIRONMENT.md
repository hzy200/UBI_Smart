---
layer: L3（第 4 节版本快照属环境属性，非契约）
doc_id: environment
title: 环境配置
owner: 项目作者
status: active
last_reviewed: 2026-10-24
review_cadence: 依赖或 Python 版本变动时
note: 声明的依赖范围见 docs/contracts/dependencies.md（代码生成）。
---

# 环境配置

从零把项目跑起来所需的**完整流程**，附当前环境的实测版本快照，供复现。

> 命令速查见 [README 快速开始](../README.md#快速开始)；这份文档讲**为什么这么做、装了什么、版本是多少**。

## 1. 环境概览

| 项 | 值 |
|---|---|
| Python 环境 | conda 环境 **`agent`**，Python **3.11.15** |
| 环境路径（本机） | `D:\anaconda3\envs\agent` |
| pip | 26.1.2 |
| 已装包数 | 239（含传递依赖） |
| 执行沙箱 | WSL2 + Ubuntu（非 root 用户），见 [USAGE.md 沙箱](USAGE.md#沙箱) |

依赖的下限与范围由 `pyproject.toml` 声明；本文第 4 节的版本是本机的**实测值**，仅作复现参考。

## 2. 前置条件

1. **Anaconda / Miniconda**（提供 `conda`）。
2. **WSL2 + Ubuntu 发行版**（agent 所有命令在沙箱里执行）：
   ```powershell
   wsl --install -d Ubuntu
   ```
   确保发行版内是**非 root** 普通用户（`agent doctor` 会检查）。
   还需要做 WSL 加固（`scripts/phase_g_smoke.py` 会检查，缺了会直接失败）：

   ```bash
   # 1) 备份
   wsl -d Ubuntu -u root -- cp /etc/wsl.conf /etc/wsl.conf.bak
   # 2) 在 /etc/wsl.conf 增加：
   #    [interop]
   #    appendWindowsPath=false
   # 3) 重启该发行版使配置生效
   wsl --terminate Ubuntu
   ```

   代价是 WSL 内不再继承 Windows `PATH`（`code`、`notepad` 等宿主命令
   不可直接调用）；这正是加固目的：防止 DLL 劫持与宿主凭据进入沙箱。
3. 一个 DeepSeek API Key（`https://platform.deepseek.com`）。
4. （可选）**bubblewrap**，用于内核级隔离（`AGENT_SHELL_SANDBOX=bwrap`）：
   ```bash
   wsl -d Ubuntu -- sudo apt-get install -y bubblewrap
   ```
5. （前端开发）**Node.js 18+ / npx**：修改 `frontend/src/*.ts` 后运行
   `python scripts/build_frontend.py` 重新生成 `static/app.js`；
   CI 会重建并检查生成物漂移，同时跑 `tsc --noEmit`。

## 3. 从零配置（完整流程）

```bash
# 1) 创建并激活环境
conda create -n agent python=3.11 -y
conda activate agent

# 2) 在项目根目录，可编辑安装 + 各组依赖
pip install -e ".[dev,ui,web]"

# 3) 配置密钥/参数
cp .env.example .env          # 填入 DEEPSEEK_API_KEY

# 4) 初始化沙箱工作区（会创建 $HOME/agent-ws 并打印实际路径）
agent sandbox-init

# 5) 环境自检（不需要 API Key）
agent doctor

# 6) 验证开发链
make check                    # ruff + 快反馈测试
```

`pip install -e` 是**可编辑安装**：源码改动立即生效，`agent` 命令随之更新。

### extra 组

| extra | 装了它才能用 |
|---|---|
| （无） | `agent doctor` / `sandbox-init` / `chat` / `run` 等运行时命令 |
| `dev` | `pytest` / `ruff` / `pytest-xdist` / `pytest-cov` —— 跑测试与 lint |
| `ui` | `agent tui`（Textual） |
| `web` | `agent web`（FastAPI + uvicorn） |
| `desktop` | `agent gui`（pywebview 窗口，需同时装 `web`） |
| `secrets` | GUI 注入 API Key（OS 密钥环） |
| `db` | MySQL 驱动、Alembic 迁移与 `--migrate-only` |
| `events` | Redis Streams，多实例 SSE 重放 |
| `build` | Windows Portable 构建（PyInstaller） |
| `embeddings` | 记忆向量检索（fastembed 本地模型） |

> ⚠️ 激活环境是**必须**的：`agent` 命令装在环境自己的 `Scripts/` 下
> （`D:\anaconda3\envs\agent\Scripts`），未激活时不在 PATH，直接敲 `agent` 会「找不到命令」。

### Linux 服务器部署（Phase D）

控制面与 Agent Server 可以装在 Linux 主机上，不依赖 WSL：

```bash
sudo apt-get install -y python3.12-venv
sudo python3 -m venv /opt/coding-agent/venv
sudo /opt/coding-agent/venv/bin/pip install "/path/to/ubismart[web,db]"
sudo packaging/systemd/install.sh --python /opt/coding-agent/venv/bin/python
```

- 安装脚本创建 `coding-agent` 用户与 `/etc/coding-agent`、`/var/lib/coding-agent`、
  `/srv/coding-agent/workspaces`，并注册两个 systemd 单元；
- MySQL 初始化：`mysql -u root -p < packaging/mysql/init.sql`（运行账号
  `coding_agent` + 迁移账号 `coding_agent_migrator`），然后在
  `/etc/coding-agent/control.env` 配置 `AGENT_CONTROL_DB_URL`、
  `AGENT_CONTROL_DB_AUTO_CREATE=false`；
- 企业账号：`AGENT_WEB_ACCOUNTS_ENABLED=true`、
  `AGENT_WEB_ACCOUNTS_REQUIRE_MYSQL=true`、`AGENT_SECRET_MASTER_KEY`，
  然后 `agent admin create --username admin --role owner`；管理员访问 `/admin`
  管理用户、额度与上游 Key；表结构与保留策略见 [DATABASE.md](DATABASE.md)；
- A2 的 `ExecStartPre --migrate-only` 在启动前迁移，迁移前自动备份；
- 备份/恢复：`scripts/backup_control_db.py` / `restore_control_db.py`；
- 故障演练：`python scripts/phase_d_smoke.py`（不需要 API Key）；
- 卸载：`sudo packaging/systemd/install.sh --uninstall`（保留配置与数据）。

### 注册 WSL 门禁 runner

`ci.yml` 跑在 Linux 托管 runner 上，**没有 WSL2**，所以沙箱层（路径守卫、
写前快照、命令分级、文件写工具）在那边一行都跑不到。这部分由
`.github/workflows/sandbox.yml` 守，它需要一个自托管 runner。

机器要求：

- Windows 10/11 + WSL2；
- WSL 内装好项目发行版（默认 `CodingAgent`，见 `scripts/build_wsl_distro.py`），
  且发行版里的默认用户**不是 root**（`agent doctor` 会检查）；
- Python 3.11+（runner 会 `pip install -e ".[dev,ui,web,db]"`）。

注册（在仓库 Settings → Actions → Runners → New self-hosted runner 拿 token）：

```powershell
mkdir C:\actions-runner; cd C:\actions-runner
# 下载并解压 actions-runner-win-x64 后：
.\config.cmd --url https://github.com/<owner>/<repo> `
  --token <RUNNER_TOKEN> `
  --name ca-wsl-1 `
  --labels wsl `
  --runasservice
```

**label 必须是 `wsl`**：`sandbox.yml` 与 `llm.yml` 的 eval job 都按这个 label
找 runner。用默认的 `self-hosted`/`Windows` 不会命中。

验证（不需要开 PR）：

```bash
gh api repos/<owner>/<repo>/actions/runners \
  --jq '.runners[] | select(.status=="online") | [.name, ([.labels[].name]|join(","))] | @tsv'
```

应当看到 `ca-wsl-1  self-hosted,wsl,...`。

没注册时不会卡住 PR：`sandbox.yml` 的 `preflight` job 探测不到在线 runner 就
让 `wsl` job 直接跳过，并在该次运行的 Step Summary 里打一条
「跳过不等于通过」的 warning。**看到这条 warning 的运行不能当成沙箱层验收。**

注册完成后还有两步：

1. 把 `Sandbox / sandbox-gate` 设为分支保护的 required check，否则"有跑但不拦合并"：
   ```bash
   GITHUB_TOKEN=... python scripts/check_sandbox_gate.py --repo <owner>/<name> --branch main
   ```
2. 需要真实模型评测时，在同一仓库设置变量 `WSL_RUNNER_READY=true`（`llm.yml`
   的 `llm-eval` 用它做成本开关；默认关闭）。

### 安全 / 性能 / 迁移验收（Phase F）

```bash
pytest -m "not llm" tests/unit/test_phase_f_security.py -q
python scripts/phase_f_drill.py        # SQLite；加 --mysql-url 跑独立测试库
python scripts/phase_f_bench.py       # 性能趋势，不设阈值
```

WSL/bwrap 的真实隔离用例需要平台执行面：Windows 本地 `pytest -m wsl`，
Linux 用 `pytest -m execution` 与 `pytest tests/integration/test_bwrap.py`。

## 4. 实测版本快照

当前环境（2026-10-04 首测，2026-10-23 复核）直接依赖的 install 版本：

| 分组 | 包 | 版本 |
|---|---|---|
| 运行时 | `langgraph` | 1.2.9 |
| 运行时 | `langgraph-checkpoint-sqlite` | 3.1.1 |
| 运行时 | `aiosqlite` | 0.22.1 |
| 运行时 | `langchain-core` | 1.5.1 |
| 运行时 | `langchain-openai` | 1.4.1 |
| 运行时 | `langsmith` | 0.10.10 |
| 运行时 | `pydantic` | 2.13.4 |
| 运行时 | `pydantic-settings` | 2.14.2 |
| 运行时 | `typer` | 0.27.0 |
| 运行时 | `rich` | 15.0.0 |
| 运行时 | `python-dotenv` | 1.2.2 |
| 开发 | `pytest` | 9.1.1 |
| 开发 | `pytest-xdist` | 3.8.0 |
| 开发 | `pytest-cov` | 7.1.0 |
| 开发 | `ruff` | 0.16.10 |
| UI | `textual` | 8.2.8 |
| Web | `fastapi` | 0.141.1 |
| Web | `uvicorn` | 0.52.1 |
| Desktop | `pywebview` | 6.2.1 |
| Secrets | `keyring` | 25.7.0 |

Python 3.11.15 · pip 26.1.2 · 环境内共 257 个包。

> 这段是**实测快照**，会随环境漂移；声明依赖以 `pyproject.toml` 与
> `docs/contracts/dependencies.md` 为准。
> 复核：`python scripts/snapshot_env.py --check`；
> 重生成表格：`python scripts/snapshot_env.py`（需在 `agent` 环境运行）。

## 5. 复现与导出

`pyproject.toml` 只约束版本**范围**；要精确复现，导出实测版本：

```bash
# 全环境精确版本（含传递依赖）
pip freeze > requirements.lock.txt

# 或只导出显式安装的包（可用 conda 重建）
conda env export --from-history -n agent > environment.yml
```

重建：

```bash
conda env create -f environment.yml -n agent   # 或 requirements.lock.txt 方式
conda activate agent
pip install -e ".[dev,ui,web]"                 # 再装回本项目的可编辑安装
```

> 本仓库**未提交** `requirements.lock.txt` / `environment.yml` —— 它们把本机全部传递依赖
> 一起冻结，跨平台恢复性一般。需要时按上面命令自行导出即可。

## 6. 用普通 venv 替代 conda

```bash
python -m venv .venv
.venv/Scripts/activate        # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev,ui,web]"
```

后续安装与运行命令与 conda 完全一致。`scripts/demo.py` 会依次在当前环境 / PATH / `.venv`
中定位 `agent` 入口，两种布局都支持（用 `sysconfig` 定位环境自己的 `Scripts/`）。

## 7. 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| `agent: command not found` | 未激活环境 —— `conda activate agent`（或 `.venv` 激活） |
| `pytest: error: unrecognized arguments: -n` | 缺 `pytest-xdist`（`-n auto` 依赖它）—— `pip install -e ".[dev]"` |
| `pip install` 很慢 / 超时 | 换国内镜像源，或 `pip install -e . -i <index-url>` |
| `AGENT_SHELL_SANDBOX=bwrap` 报「不可用」 | 沙箱内没装 bubblewrap —— `wsl -d Ubuntu -- sudo apt-get install -y bubblewrap`；或改回 `off` |
| `agent doctor` 报沙箱用户是 root | 该 WSL 发行版默认用户为 root，隔离形同虚设 —— 改用普通用户 |
| 沙箱内命令找不到工具（如 `rg`） | 可选安装：`ripgrep` 装了检索更快（`doctor` 会显示当前后端） |
| WSL 内原来能用的 Windows 命令突然找不到 | 已按加固要求设置 `appendWindowsPath=false`；这是预期行为，改用 WSL 内对应工具 |
| `phase_g_smoke.py` 报 `appendWindowsPath 未设为 false` | 按第 2 节写入 `/etc/wsl.conf` 并 `wsl --terminate Ubuntu` 后重跑 |
| 改了 `AGENT_CONTROL_DB_URL` 等环境变量但不生效 | 配置优先级是 `.env > 环境变量`，当前目录的 `.env` 会覆盖；隔离测试请在不含 `.env` 的临时目录启动 |

## 8. 相关文档

- [README.md](../README.md) —— 项目概览与快速开始
- [USAGE.md](USAGE.md) —— 配置来源、工作流、故障排查
- [THREAT_MODEL.md](THREAT_MODEL.md) —— 沙箱隔离的威胁模型与 `bwrap` 边界
