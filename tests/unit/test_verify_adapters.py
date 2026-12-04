"""验证适配器的选择与安全口径（RFC-0013 P2）。

不碰沙箱：直接构造 ProbeResult 的标记行。重点钉住：
- polyglot 优先级；
- manifest 派生命令在自动 verify 下必须被跳过；
- 失败子集重跑只接受安全路径。
"""

from __future__ import annotations

from ubismart.tools.testrun import (
    _NODE_TEST_PATH,
    _selected_command_for,
    parse_failed_tests,
)
from ubismart.tools.verify_adapters import (
    ProbeResult,
    VerifyCommand,
    select_command,
)


def _probe(*lines: str) -> ProbeResult:
    """用给定标记行构造探测结果。"""
    return ProbeResult(list(lines))


def test_cargo_wins_over_python_and_node() -> None:
    """仓库同时存在多种生态时，cargo 的优先级最高。"""
    command = select_command(
        _probe(
            "FILE Cargo.toml",
            "DIR tests",
            "HAS pytest",
            "FILE package.json",
            "NPM test",
            "BIN node_modules/.bin/jest",
        ),
        allow_manifest=False,
    )
    assert command is not None
    assert command.adapter == "cargo"
    assert command.command == "cargo test"


def test_python_project_uses_project_interpreter() -> None:
    """探测到 .venv 解释器时优先用它跑 pytest，并支持失败子集重跑。"""
    command = select_command(
        _probe("DIR tests", "HAS pytest", "PY .venv/bin/python"),
        allow_manifest=False,
    )
    assert command is not None
    assert command.adapter == "pytest"
    assert command.command == ".venv/bin/python -m pytest -q"
    assert command.supports_selected is True


def test_jest_is_host_fixed_and_selectable() -> None:
    """本地 jest 命令是宿固定的（非 manifest 派生），支持按路径选测。"""
    command = select_command(
        _probe("FILE package.json", "NPM test", "BIN node_modules/.bin/jest"),
        allow_manifest=False,
    )
    assert command is not None
    assert command.adapter == "jest"
    assert command.manifest_derived is False
    assert command.supports_selected is True


def test_npm_manifest_is_skipped_by_auto_verify() -> None:
    """manifest 派生的 `npm test` 在自动 verify 下跳过，仅在显式允许时启用。"""
    probe = _probe("FILE package.json", "NPM test", "BIN npm")

    assert select_command(probe, allow_manifest=False) is None
    command = select_command(probe, allow_manifest=True)
    assert command is not None
    assert command.command == "npm test --silent"
    assert command.manifest_derived is True


def test_pnpm_and_yarn_are_selected_by_lockfile() -> None:
    """按锁文件名选择对应的包管理器命令。"""
    pnpm = select_command(
        _probe(
            "FILE package.json",
            "NPM test",
            "BIN pnpm",
            "FILE pnpm-lock.yaml",
        ),
        allow_manifest=True,
    )
    yarn = select_command(
        _probe(
            "FILE package.json",
            "NPM test",
            "BIN yarn",
            "FILE yarn.lock",
        ),
        allow_manifest=True,
    )
    assert pnpm is not None and pnpm.command == "pnpm test"
    assert yarn is not None and yarn.command == "yarn test"


def test_make_is_skipped_by_auto_verify() -> None:
    """`make test` 是 manifest 派生，自动 verify 不执行，仅显式允许时启用。"""
    probe = _probe("MAKE test")

    assert select_command(probe, allow_manifest=False) is None
    command = select_command(probe, allow_manifest=True)
    assert command is not None
    assert command.command == "make test"
    assert command.manifest_derived is True


def test_maven_prefers_system_binary_over_wrapper() -> None:
    """有系统 mvn 时用系统命令；只有 wrapper 时自动 verify 跳过。"""
    system = select_command(
        _probe("FILE pom.xml", "BIN mvn", "BIN ./mvnw"),
        allow_manifest=False,
    )
    wrapper = select_command(
        _probe("FILE pom.xml", "BIN ./mvnw"), allow_manifest=False
    )

    assert system is not None and system.command == "mvn -q test"
    assert system.manifest_derived is False
    assert wrapper is None


def test_gradle_wrapper_is_manifest_derived() -> None:
    """gradlew 属 manifest 派生：显式允许才执行，自动 verify 跳过。"""
    system = select_command(
        _probe("FILE build.gradle", "BIN gradle"), allow_manifest=False
    )
    wrapper = select_command(
        _probe("FILE build.gradle", "BIN ./gradlew"), allow_manifest=True
    )
    auto_wrapper = select_command(
        _probe("FILE build.gradle", "BIN ./gradlew"), allow_manifest=False
    )

    assert system is not None and system.command == "gradle test --console=plain"
    assert wrapper is not None and wrapper.manifest_derived is True
    assert auto_wrapper is None


def test_dotnet_and_cmake_are_detected() -> None:
    """csproj 与 CMakeLists 也能被识别为验证适配器。"""
    dotnet = select_command(
        _probe("HAS csproj", "BIN dotnet"), allow_manifest=False
    )
    cmake = select_command(
        _probe("FILE CMakeLists.txt", "BIN cmake", "BIN ctest"),
        allow_manifest=False,
    )

    assert dotnet is not None and dotnet.command == "dotnet test --nologo"
    assert cmake is not None and cmake.adapter == "cmake"


def test_typescript_syntax_fallback() -> None:
    """无测试框架但装了 tsc 时，用类型检查作为 kind=syntax 的兜底。"""
    command = select_command(
        _probe(
            "FILE package.json",
            "NPM test",
            "FILE tsconfig.json",
            "BIN node_modules/.bin/tsc",
        ),
        allow_manifest=False,
    )

    assert command is not None
    assert command.adapter == "tsc"
    assert command.kind == "syntax"


def test_python_syntax_fallback() -> None:
    """只有 python 时用语法检查兜底，kind=syntax。"""
    command = select_command(_probe("HAS python"), allow_manifest=False)

    assert command is not None
    assert command.adapter == "python-syntax"
    assert command.kind == "syntax"


def test_jest_selected_command_accepts_only_safe_test_paths() -> None:
    """失败子集重跑只接受仓库内测试路径，越界路径被丢弃。"""
    command = VerifyCommand(
        "./node_modules/.bin/jest --ci --silent",
        adapter="jest",
        supports_selected=True,
    )

    selected = _selected_command_for(
        command, ("src/a.test.ts", "src/b.spec.js", "../../evil.test.js")
    )
    assert selected == (
        "./node_modules/.bin/jest --ci --silent --runTestsByPath "
        "src/a.test.ts src/b.spec.js"
    )
    assert _NODE_TEST_PATH.match("src/a.test.ts")


def test_custom_pytest_command_still_supports_selection() -> None:
    """自定义 pytest 命令默认支持追加 node id 形式的选测参数。"""
    command = VerifyCommand("python3 -m pytest -q", adapter="custom")

    assert _selected_command_for(command, ("tests/a.py::test_x",)) == (
        "python3 -m pytest -q tests/a.py::test_x"
    )


def test_jest_selected_command_rejects_non_test_paths() -> None:
    """非测试文件路径不被当作失败用例重跑，返回空命令。"""
    command = VerifyCommand(
        "./node_modules/.bin/jest", adapter="jest", supports_selected=True
    )

    assert _selected_command_for(command, ("src/index.ts",)) == ""


def test_parses_other_ecosystem_failures() -> None:
    """能从各生态的失败输出里解析出失败用例标识。"""
    node = "FAIL src/a.test.ts > suite > works\n"
    gradle = "com.example.OrderTest > shipsOrder FAILED\n"
    maven = "[ERROR] com.example.OrderTest.shipsOrder:42 expected\n"
    dotnet = "  Failed Namespace.OrderTest.ShipsOrder [12 ms]\n"
    ctest = "1/3 Test #1: order_test ...***Failed  0.02 sec\n"

    assert parse_failed_tests(node) == ["src/a.test.ts"]
    assert parse_failed_tests(gradle) == ["com.example.OrderTest.shipsOrder"]
    assert parse_failed_tests(maven) == ["com.example.OrderTest.shipsOrder"]
    assert parse_failed_tests(dotnet) == ["Namespace.OrderTest.ShipsOrder"]
    assert parse_failed_tests(ctest) == ["order_test"]
