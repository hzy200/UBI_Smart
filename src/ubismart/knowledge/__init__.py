"""深层工作流的知识产物（RFC-0009）。

对外只暴露架构索引/简报与跨模块变更契约；文档索引、证据库、创新抽取、
judge 等模块按需直接导入。所有能力由总开关控制，默认关闭时旧路径不变。
"""

from ubismart.knowledge.architecture import (
    ArchIndex,
    apply_change_contract,
    arch_brief,
    build_arch_index,
    build_change_contract,
    impact_analysis,
)

__all__ = [
    "ArchIndex",
    "arch_brief",
    "apply_change_contract",
    "build_arch_index",
    "build_change_contract",
    "impact_analysis",
]
