"""A3 Agent Server 的领域路由。

按领域拆成独立模块，每个 `register_*_routes` 只注册一条链路，避免入口
`agent_server.py` 膨胀：

- `lifecycle`：运行/流/恢复/steer/审批/状态/历史；
- `workspace`：文件/Git/项目探测、快照恢复、上传；
- `workspace_import`：目录导入、归档上传、回滚与归档恢复；
- `state`：checkpoint/fork/rewind、记忆、审计、会话索引、恢复中心；
- `library`：每用户资料库的异步任务与检索。

路由只做请求编排与错误映射，状态与副作用仍由 `AgentRuntime`/A4 负责。
"""
