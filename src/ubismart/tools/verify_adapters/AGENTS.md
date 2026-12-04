<!-- owner: 项目作者 · last_reviewed: 2026-12-02 -->

# verify_adapters/ · 验证适配器

## 硬约束

- 自动 verify 一律 `allow_manifest=False`：只执行命令文本由宿主固定的适配器。
  `manifest_derived=True` 的（`npm test` / `make test` / `./mvnw` / `./gradlew`）
  只能在走审批的 `run_tests` 口径下使用。
- 适配器只**探测与返回命令**，不执行、不读模型文本；命令参数必须由宿主拼好，
  不接受模型给的命令片段。
- 新增适配器必须同时给出：`adapter` 名、`kind=tests|syntax`、是否
  `manifest_derived`、是否支持失败子集重跑。
- 没有测试命令时保留语法兜底（Python `ast.parse` / TypeScript `tsc --noEmit`），
  不允许把 `not_configured` 当作验证通过。

## 排序

`cargo → go → pytest → jest → vitest → maven → gradle → dotnet → cmake →
npm → make → tsc(syntax) → python(syntax)`。越具体的生态越靠前。

## 测试

- `pytest -m "not wsl and not wsl_env and not llm" tests/unit/test_verify_adapters.py`
- 集成探测：`pytest -m wsl tests/integration/test_verify.py`
