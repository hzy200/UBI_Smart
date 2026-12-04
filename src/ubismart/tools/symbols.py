"""符号检索工具：按名字定位 Python 类/函数/方法（LSP-lite）。"""

from __future__ import annotations

import threading
import time

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from ubismart.codeintel.lsp import (
    LspClient,
    command_from_settings,
)
from ubismart.codeintel.python_index import collect_python_sources
from ubismart.codeintel.symbols import (
    Symbol,
    extract_symbols,
    render_symbols,
)
from ubismart.config import Settings
from ubismart.sandbox.wsl_exec import WslSandbox, resolve_workspace
from ubismart.tools.artifacts import CallArtifact, pack

SYMBOL_SEARCH = "symbol_search"

SYMBOL_SEARCH_DESCRIPTION = """\
按名字搜索 Python 类/函数/方法，返回定义位置（文件:行号）。

何时使用：知道符号名，想快速定位定义；比全文 grep 更精确。
限制：只覆盖 Python AST 可见的类/函数/方法，不做跨语言或类型推断。
"""


class SymbolSearchInput(BaseModel):
    """`symbol_search` 的参数；`limit` 上限 50，避免一次返回过多定义。"""

    query: str = Field(description="符号名或名字片段，例如 DiscountService")
    limit: int = Field(default=20, ge=1, le=50)
    reason: str = Field(description="搜索这个符号的意图，一句话说明")


def build_symbol_tool(
    settings: Settings,
    sandbox: WslSandbox,
    *,
    allow_lsp: bool = True,
) -> BaseTool:
    """构建 `symbol_search` 工具：优先 LSP，失败后回退 Python AST 索引。

    参数：
    - `settings`：`lsp_command`/`lsp_timeout` 控制 LSP；`symbol_index_ttl_s`
      控制 AST 索引缓存时长。
    - `sandbox`：用于采集 Python 源码。
    - `allow_lsp`：False 时直接走 AST（只读会话或 LSP 未配置）。

    LSP 首次失败后会被永久禁用（`lsp_disabled=True`），避免每次调用都等超时；
    AST 索引带 TTL 缓存，TTL<=0 时每次重建。
    """
    root = resolve_workspace(settings, sandbox)
    lsp_lock = threading.Lock()
    lsp_client: LspClient | None = None
    lsp_disabled = not allow_lsp

    def _lsp_symbols(query: str, limit: int) -> list[Symbol] | None:
        """通过 LSP `workspace/symbol` 查询；不可用或失败返回 None 以回退 AST。"""
        nonlocal lsp_client, lsp_disabled
        if not allow_lsp or not settings.lsp_command or lsp_disabled:
            return None
        with lsp_lock:
            try:
                if lsp_client is None or not lsp_client.alive():
                    lsp_client = LspClient(
                        command_from_settings(settings.lsp_command),
                        root=root,
                        timeout=settings.lsp_timeout,
                    )
                    lsp_client.initialize()
                return lsp_client.workspace_symbol(query)[:limit]
            except Exception:  # noqa: BLE001 - LSP 失败回退 AST
                lsp_disabled = True
                if lsp_client is not None:
                    lsp_client.close()
                    lsp_client = None
                return None

    cached_symbols: list[Symbol] | None = None
    cached_at = 0.0

    def _ast_symbols(query: str, limit: int) -> list[Symbol]:
        """基于 AST 的降级检索；按名/限定名包含匹配，结果按路径与行号排序。"""
        nonlocal cached_symbols, cached_at
        ttl = float(getattr(settings, "symbol_index_ttl_s", 10.0) or 0.0)
        now = time.monotonic()
        if (
            cached_symbols is None
            or ttl <= 0
            or now - cached_at > ttl
        ):
            cached_symbols = extract_symbols(
                collect_python_sources(sandbox, root)
            )
            cached_at = now
        needle = str(query or "").strip().lower()
        if not needle:
            return []
        matches = [
            symbol
            for symbol in cached_symbols
            if needle in symbol.name.lower()
            or needle in symbol.qualified.lower()
        ]
        matches.sort(key=lambda item: (item.path, item.line, item.qualified))
        return matches[: max(1, int(limit))]

    def _run(query: str, limit: int = 20, reason: str = "") -> str:
        """工具入口：先 LSP 后 AST，输出按 `max_output_chars` 截断。"""
        symbols = _lsp_symbols(query, limit)
        if not symbols:
            symbols = _ast_symbols(query, limit)
        text = f"[符号检索] {reason}\n{render_symbols(symbols)}"
        if len(text) > settings.max_output_chars:
            text = text[: settings.max_output_chars] + "\n…（输出已截断）"
        artifact = CallArtifact(tool=SYMBOL_SEARCH, ok=True)
        return pack(text, artifact)

    return StructuredTool.from_function(
        func=_run,
        name=SYMBOL_SEARCH,
        description=SYMBOL_SEARCH_DESCRIPTION,
        args_schema=SymbolSearchInput,
    )
