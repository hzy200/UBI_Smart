"""llm 包入口：对外只暴露 `build_llm`。

这一层只做模型接入与预算（客户端、多 provider 路由、限流/计费、上下文裁剪、
提示词组装），不决定任务如何编排。其余子模块按需从各自路径导入，避免在
包初始化时连带加载重依赖。
"""

from ubismart.llm.deepseek import build_llm

# 公共 API 白名单：仅导出构建入口，其余实现细节不进入包的命名空间。
__all__ = ["build_llm"]
