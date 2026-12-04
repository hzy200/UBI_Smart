# ADR-0045：验证命令按生态适配，manifest 命令仍只走审批

- **Status**：accepted
- **Date**：2026-12-02
- **Deciders**：项目作者
- **Owner**：项目作者

## Context

原验证探测只有一个函数，识别 Cargo/Go/pytest，`make test`/`npm test` 只有在
`allow_manifest=True` 的口径下才可用。企业、遗留、工业仓库大量使用
Node/JVM/.NET/CMake，自动 verify 在这些项目上长期落在 `not_configured` 或
Python 语法兜底，等于“没验证”。

同时有一条已固化的安全约束：自动 verify 不过审批，**不能执行命令文本来自
工作区文件的命令**。`make test` 跑什么写在 Makefile 里，`npm test` 跑什么写在
package.json 里，而这两个文件模型用 `file_write` 就能改。若把新生态的
manifest 命令直接放进自动 verify，会把这条边界重新打开。

候选方案：

1. **继续在单函数里堆 if**：改动集中，但生态一多就不可测，优先级和安全口径
   容易混在一起。
2. **允许一个全局开关打开 manifest 自动 verify**：实现快，但自动 verify 没有
   审批，开关一开就是绕过命令分级的第二条执行路径。
3. **按生态适配器注册**：每个适配器声明命令、类型与是否 manifest 派生；
   自动 verify 只选宿主固定命令，manifest 命令留给走审批的 `run_tests`。

## Decision

选择方案 3：

- `tools/verify_adapters/` 负责探测与选择；顺序为
  `cargo → go → pytest → jest → vitest → maven → gradle → dotnet → cmake →
  npm → make → tsc(syntax) → python(syntax)`。
- 每个 `VerifyCommand` 带 `manifest_derived` 与 `supports_selected`。
  `allow_manifest=False` 时跳过所有 manifest 派生项；`run_tests` 仍默认 True。
- 仓库内 wrapper（`./mvnw`、`./gradlew`）视为 manifest 派生；系统二进制
  （`mvn`、`gradle`、`dotnet`、`cmake`）视为宿主固定命令。
- 失败子集重跑只对 pytest（nodeid）与 Jest/Vitest（安全测试文件路径）启用；
  其它适配器退回完整套件。
- 无测试命令时保留语法兜底：Python `ast.parse`、TypeScript `tsc --noEmit`。
- 不新增“自动 verify 允许 manifest”的配置开关。

## Consequences

### 好的

- 企业/遗留/工业仓库能使用宿主验证，而不是只剩语法兜底。
- 安全口径集中在一个字段上，测试可以直接钉住“自动 verify 跳过 manifest”。
- 失败子集重跑与三态验证（ok/failed/not_configured）保持原语义。

### 坏的 / 代价

- 边界仍有模糊处：`mvn test`、`dotnet test`、`cmake --build` 的命令文本固定，
  但构建文件仍会执行项目定义的插件/目标；这与既有 `cargo test` 的口径一致，
  不是新增承诺。
- `node_modules/.bin/jest`、`.venv/bin/python` 这类工作区可执行文件仍可能被
  模型替换；这是既有风险，不在本 ADR 新增或消除。
- 非 Python 的 issue 解析是尽力而为，失败定位信息不如 pytest 完整。
- 多生态探测仍只启动一次 `wsl.exe`，但适配器列表增长后需要持续补 fixture。

### 中性 / 需要留意

- Jest/Vitest 的失败子集只接受 `*.test.*` / `*.spec.*` 路径；测试名不参与命令拼接。
- Maven/Gradle 的系统二进制与 wrapper 走不同安全口径，部署环境应优先安装系统版本。

## 复核

- **Verified by**：
  - `pytest -m "not wsl and not wsl_env and not llm" tests/unit/test_verify_adapters.py`
  - `pytest -m "not wsl and not wsl_env and not llm" tests/unit/test_testrun_parse.py tests/unit/test_failure_signature.py`
  - `pytest -m wsl tests/integration/test_verify.py`
- **Revisit when**：
  - 需要支持新的构建系统或测试运行器；
  - 决定为自动 verify 引入 manifest 白名单（必须先改本 ADR 与威胁模型）；
  - Jest/Vitest 的路径选择被证明不足以覆盖常见失败形态。
