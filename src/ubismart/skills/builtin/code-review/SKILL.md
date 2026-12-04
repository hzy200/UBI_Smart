---
name: code-review
description: 对一段改动做结构化代码审查并给出可执行结论
when_to_use: 用户要求 review、审查 diff、检查改动风险或提交前自查时
version: 1
references: [references/checklist.md]
allowed_tools: [file_read, search_code, find_files, git_diff, git_status, run_tests]
---
# 代码审查流程

1. 先明确审查范围：diff、目标分支、影响模块；范围不清时先问。
2. 读改动与相邻上下文，不只看新增行。
3. 按 `references/checklist.md` 检查：正确性、边界、错误处理、安全、
   并发、性能、可测试性、兼容性。
4. 需要时运行相关测试或静态检查；不要用“看起来没问题”代替证据。
5. 输出按严重度分组：阻断、应修、建议；每条给出文件/行号、原因、
   最小修复建议。没有发现问题时说明检查了什么、哪些没覆盖。

约束：

- 不修改代码，除非用户明确要求“修复”。
- 不把风格偏好写成阻断项。
- 结论必须能被 diff 或测试证据支撑。
