"""AST 符号检索（LSP-lite）。

完整 LSP 需要语言服务器、文档同步与增量诊断；这里先提供**静态符号搜索**：
按名字找类/函数/方法及定义位置。对 Python 项目足够定位入口，且不引入
外部进程。真实 LSP 适配仍是后续工作。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Symbol:
    """一个可检索的代码符号：名字、类型、所在文件与行号。

    是 AST 索引与 LSP 结果的统一表示；`parent` 记录所属类名，
    用于拼出 `Class.method` 这样的限定名。
    """

    name: str
    kind: str
    path: str
    line: int
    parent: str = ""

    @property
    def qualified(self) -> str:
        """限定名：有父类时返回 `Parent.name`，否则就是 `name`。"""
        return f"{self.parent}.{self.name}" if self.parent else self.name


def extract_symbols(sources: dict[str, str]) -> list[Symbol]:
    """从 `{路径: 源码}` 中静态提取顶层类/函数与类内方法。

    只解析模块顶层与类体一层，不做完整作用域分析；语法错误的文件
    直接跳过，不影响其余文件的索引。这是 `symbol_search` 在没有 LSP
    时的兜底路径。
    """
    symbols: list[Symbol] = []
    for path, source in sources.items():
        normalized = str(path).replace("\\", "/").lstrip("./")
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                symbols.append(
                    Symbol(node.name, "class", normalized, node.lineno)
                )
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        kind = (
                            "async method"
                            if isinstance(child, ast.AsyncFunctionDef)
                            else "method"
                        )
                        symbols.append(
                            Symbol(
                                child.name,
                                kind,
                                normalized,
                                child.lineno,
                                parent=node.name,
                            )
                        )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = (
                    "async function"
                    if isinstance(node, ast.AsyncFunctionDef)
                    else "function"
                )
                symbols.append(
                    Symbol(node.name, kind, normalized, node.lineno)
                )
    return symbols


def search_symbols(
    sources: dict[str, str], query: str, *, limit: int = 20
) -> list[Symbol]:
    """按名字子串匹配符号（大小写不敏感），稳定排序后截断。

    参数:
        sources: `{路径: 源码}`。
        query: 查询子串；空串返回空列表。
        limit: 最多返回条数，至少 1 条。

    返回:
        命中符号，按 `(路径, 行号, 限定名)` 排序。
    """
    needle = str(query or "").strip().lower()
    if not needle:
        return []
    matches = [
        symbol
        for symbol in extract_symbols(sources)
        if needle in symbol.name.lower()
        or needle in symbol.qualified.lower()
    ]
    matches.sort(key=lambda item: (item.path, item.line, item.qualified))
    return matches[: max(1, int(limit))]


def render_symbols(symbols: list[Symbol]) -> str:
    """把符号列表渲染成 `路径:行号 [类型] 限定名` 的多行文本。"""
    if not symbols:
        return "未找到匹配的符号。"
    return "\n".join(
        f"{item.path}:{item.line} [{item.kind}] {item.qualified}"
        for item in symbols
    )
