<!-- owner: 项目作者 · last_reviewed: 2026-12-02 -->

# scenarios/ · 场景画像

场景是**数据**，不是权限：profile 只描述路径偏好、预算与提示模块，
不得携带工具白名单、审批绕过或网络放行开关。

## 硬约束

- 解析顺序固定：`显式指定 > 规则信号 > fallback general`。
- 未知/非法 profile、损坏覆盖文件、未知字段：回退 `general`，记录
  `source=invalid|fallback`，**不中断运行、不扩大权限**。
- 覆盖文件只允许修改内置 profile 字段，**不允许新增 id**；内置 profile ≤7。
- `network_lab` 的 `requires_explicit=True` 是安全属性：规则层永不自动选择。
- P0 不调模型；`AGENT_SCENARIO_LLM_RESOLVE` 默认关，后续启用也必须校验输出。

## 接入点

- `runtime/core.py`：run 开始时解析并注入 `scenario/scenario_source/scenario_signals`。
- `config.py`：`AGENT_SCENARIO_PROFILE`（默认 auto）、`AGENT_SCENARIO_CONFIG`。
- `audit/models.py`：`run_start` 记录 scenario 与来源。
- `tests/eval/harness.py`：task trace 记录 scenario/task_graph/worker_outcomes。

## 测试

- `pytest -m "not wsl and not wsl_env and not llm" tests/unit/test_scenarios.py`
- `python scripts/gen_contracts.py --check`
