# ADR-0042：沙箱内存上限默认关闭

- **Status**：accepted
- **Date**：2026-11-14
- **Deciders**：项目作者
- **Owner**：项目作者

## Context

沙箱有两层资源限制：沙箱内 `ulimit` 与 `timeout`（`sandbox/limits.py`）。
CPU 时间 600s、单文件 512MB、进程数 1024 默认开启；**内存（`ulimit -v`）默认 0（不限制）**。

候选方案：

1. 默认开启固定内存上限（如 2GB）；
2. 默认开启但按工具链类型分级；
3. 保持默认关闭，提供 `AGENT_SHELL_MEMORY_MB` opt-in；
4. 用 cgroup 替代 `ulimit -v`。

真实约束：JVM、Node、编译器（javac / tsc / rustc）会索取远超实际 RSS 的虚拟地址空间。
`ulimit -v` 限制的是地址空间，不是 RSS；贸然设 2GB 会把正常构建打死
（例如 JVM 的 `Could not reserve enough space for object heap`）。
另一方面，不限制内存意味着一个失控的构建可以吃光宿主内存、触发 OOM killer，
在 CI / 多租户环境中影响其他任务。

## Decision

保持默认关闭，并把取舍显式化：

1. `ResourceLimits.memory_mb` 默认 0；部署可用 `AGENT_SHELL_MEMORY_MB` 显式开启。
2. `agent doctor` 输出当前四项上限；内存未开启时明确标注
   「默认；不可信仓库建议设置 `AGENT_SHELL_MEMORY_MB=2048`」。
3. 不引入 cgroup：当前 A4 的隔离档位是 WSL / bwrap，cgroup v2 的可用性与权限依赖宿主，
   超出本期交付范围。
4. 不按工具链自动分级：探测器只能看到命令名，看不到构建脚本内部 fork 的子进程，
   分级会给出虚假的安全感。

## Consequences

### 好的

- 正常构建不会被地址空间限制误杀；这是历史上真实踩过的坑。
- 需要限制的部署可以一行配置开启，且 `agent doctor` 可见。
- 不改变审批、路径守卫与 fail-closed 语义。

### 坏的 / 代价

- **默认配置下，失控构建可能耗尽宿主内存**；多租户 / CI 必须显式设置
  `AGENT_SHELL_MEMORY_MB`。
- `ulimit -v` 约束的是虚拟地址空间，不是 RSS；开启后仍不能精确限制物理内存。
- 没有 cgroup，无法按进程组 / 容器聚合计量。

### 中性 / 需要留意

- 这是**取舍**，不是技术债，不登记到 `tech-debt.yaml`。
- 不可信仓库应优先留在 `sandbox`，并显式设置内存上限；host 后端另有
  Job Object 限制（`host_broker/win_isolation.py` 的 `job_memory_mb` /
  `process_memory_mb`）。

## 复核

- **Verified by**：`pytest tests/unit/test_cli_setup.py`；
  `agent doctor` 的「沙箱资源上限」行。
- **Revisit when**：宿主普遍支持 cgroup v2、或需要多租户硬隔离时。
