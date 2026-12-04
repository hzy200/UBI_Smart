"""与业务无关的基础设施：路径、文件锁、只读缓存、请求上下文。

这些模块会被 A2/A3/A4 与前端进程共同使用，因此不依赖 `runtime`、
`control`、`web` 或任何能力层。本包还提供并发池、进程兜底、可观测性
与追踪等中立原语：

- `paths`：纯词法路径归一化与越界判断（不访问文件系统）；
- `filelock`：线程 + 跨进程文件锁，OS 锁不可用时降级；
- `concurrency`：worker/工具/WSL/LLM 共享的命名资源池；
- `blocking`：宿主 IO 专用有界线程池，隔离 WSL 等待；
- `process_runner`：不可取消/CPU 密集任务的 spawn 进程兜底；
- `read_cache`：run 级按字节 LRU 的只读缓存；
- `observability`：进程内指标、JSON 日志与事件循环 lag 看门狗；
- `tracing` / `request_context` / `secrets_store`：ASGI span、请求 id、密钥环。
"""
