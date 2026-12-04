"""独立进程入口：A2 控制面、A3 Agent Server 与本地开发服务器。

- `control_server`：A2，认证/租户/会话目录与转发，不执行工具；
- `agent_server`：A3，持有 runtime、checkpoint 与 SSE，经 A4 产生副作用；
- `server`：WSL/Linux 单进程合并形态，供桌面与单机使用。
"""
