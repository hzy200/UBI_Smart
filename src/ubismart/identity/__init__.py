"""身份与租户：访问模式、租户、Provider 档案、项目环境与指令。

本包聚合 A2（控制面）用到的身份相关能力，彼此低耦合、可单独引入：
- `access`：会话级文件访问模式（只读 / 审批写 / 自动写）及归一化；
- `tenancy`：多用户隔离，为每个用户派生独立的 workspace / 记忆 / 审计目录；
- `provider_profiles`：GUI 可管理的 provider 元数据（不含 API Key）；
- `project_env`：只读探测项目解释器与包管理器；
- `instructions`：发现并合并 `AGENTS.md` / `CLAUDE.md` 项目指令。
"""
