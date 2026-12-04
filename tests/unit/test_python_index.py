"""AST import 图、测试影响分析与 repo map。"""

from __future__ import annotations

import json

from ubismart.codeintel.python_index import (
    build_index,
    build_repo_map,
    collect_python_sources,
    related_test_files,
)
from ubismart.sandbox.wsl_exec import ExecResult

SOURCES = {
    "src/app/core.py": "def compute():\n    return 1\n",
    "src/app/api.py": "from app.core import compute\n\ndef handler():\n    return compute()\n",
    "tests/test_api.py": (
        "from app.api import handler\n\ndef test_handler():\n"
        "    assert handler()\n"
    ),
    "tests/test_other.py": "def test_other():\n    assert True\n",
}


def test_reverse_import_closure_finds_transitive_tests() -> None:
    """沿反向 import 闭包找到间接依赖某源文件的测试。"""
    index = build_index(SOURCES)

    assert related_test_files(index, ["src/app/core.py"]) == [
        "tests/test_api.py"
    ]


def test_filename_heuristic_is_used_even_without_imports() -> None:
    """没有 import 关系时，按 `test_<模块名>` 文件名启发式关联测试。"""
    sources = {
        "app/foo.py": "def f():\n    return 1\n",
        "tests/test_foo.py": "def test_f():\n    assert True\n",
    }
    index = build_index(sources)

    assert related_test_files(index, ["app/foo.py"]) == ["tests/test_foo.py"]


def test_changed_test_is_included_directly() -> None:
    """被改动的测试文件本身要直接纳入增量测试集。"""
    index = build_index(SOURCES)

    assert related_test_files(index, ["tests/test_other.py"]) == [
        "tests/test_other.py"
    ]


def test_literal_dynamic_import_is_added_to_the_graph() -> None:
    """importlib.import_module 的字面量参数会被当作静态 import 入图。"""
    sources = {
        "app/core.py": "def compute():\n    return 1\n",
        "app/api.py": (
            "import importlib\n\n"
            'mod = importlib.import_module("app.core")\n'
        ),
        "tests/test_api.py": "from app.api import handler\n",
    }
    index = build_index(sources)

    assert related_test_files(index, ["app/core.py"]) == ["tests/test_api.py"]


def test_non_literal_dynamic_import_forces_full_suite() -> None:
    """无法确定目标的动态 import 不猜，标记为 dynamic 并退回全量验证。"""
    sources = {
        "app/core.py": "def compute():\n    return 1\n",
        "app/api.py": (
            "import importlib\n\n"
            "mod = importlib.import_module(MODULE_NAME)\n"
        ),
        "tests/test_api.py": "from app.api import handler\n",
    }
    index = build_index(sources)

    assert "app/api.py" in index.dynamic
    # 无法确定 import 目标时不猜，交给全量验证。
    assert related_test_files(index, ["app/api.py"]) == []


def test_syntax_error_forces_full_suite() -> None:
    """解析失败的文件记为 unparsed，相关影响分析退回全量。"""
    sources = {
        "app/broken.py": "def broken(:\n    pass\n",
        "tests/test_broken.py": "def test_broken():\n    assert True\n",
    }
    index = build_index(sources)

    assert "app/broken.py" in index.unparsed
    assert related_test_files(index, ["app/broken.py"]) == []


def test_changed_file_missing_from_index_forces_full_suite() -> None:
    """索引里不存在的改动文件无法分析，返回空以触发全量。"""
    index = build_index(SOURCES)

    assert related_test_files(index, ["app/not_collected.py"]) == []


def test_repo_map_contains_top_level_symbols() -> None:
    """repo map 以 `路径: 符号` 形式列出顶层定义。"""
    index = build_index(SOURCES)

    text = build_repo_map(index)

    assert "src/app/core.py: def compute" in text
    assert "tests/test_api.py: def test_handler" in text


class _FakeSandbox:
    """记录命令并按需返回 payload 的假沙箱，避免真实 wsl.exe 执行。"""

    def __init__(self, payload: dict[str, str]) -> None:
        """保存索引输出并初始化命令记录。"""
        self.payload = payload
        self.commands: list[str] = []

    def run(
        self, command: str, *, cwd: str | None = None, timeout: int | None = None
    ) -> ExecResult:
        """处理根目录解析并返回索引 JSON。"""
        self.commands.append(command)
        stdout = ""
        if command.strip().startswith("realpath -m -- "):
            # SandboxFs 构造时解析根目录。
            stdout = command.strip().split("-- ", 1)[1].strip("'\"") + "\n"
        elif "AGENT_INDEX_JSON:" in command:
            stdout = "AGENT_INDEX_JSON:" + json.dumps(self.payload) + "\n"
        return ExecResult(
            command=command,
            exit_code=0,
            stdout=stdout,
            stderr="",
            duration_ms=0,
        )


def test_collect_sources_uses_one_traversal_call() -> None:
    """解析根 + 一次遍历：不能退化成"每个文件一次 wsl.exe"。"""
    sandbox = _FakeSandbox({"app/a.py": "x = 1\n"})

    sources = collect_python_sources(sandbox, "/ws")  # type: ignore[arg-type]

    assert sources == {"app/a.py": "x = 1\n"}
    assert len(sandbox.commands) == 2
    assert "os.walk" in sandbox.commands[-1]


def test_collect_sources_falls_back_to_empty_on_failure() -> None:
    """索引失败必须回退成空索引，不能把主流程带崩。"""

    class _Broken(_FakeSandbox):
        """执行失败的沙箱桩。"""
        def run(self, command, *, cwd=None, timeout=None):  # noqa: ANN001
            """记录命令并返回失败结果。"""
            self.commands.append(command)
            return ExecResult(
                command=command,
                exit_code=1,
                stdout="",
                stderr="python3: not found",
                duration_ms=0,
            )

    assert collect_python_sources(_Broken({}), "/ws") == {}  # type: ignore[arg-type]
