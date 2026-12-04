"""按生态定义的验证适配器。

排序即优先级：越具体的生态越靠前，polyglot 仓库先命中 Cargo/Go/Python，
再落到 Node/JVM/.NET/CMake，最后才是 Makefile/npm 这类 manifest 命令。
"""

from __future__ import annotations

import shlex
from collections.abc import Callable

from ubismart.tools.verify_adapters.base import ProbeResult, VerifyCommand

# 没有可识别测试时的 Python 降级验证：只做语法解析，不写工作区。
PYTHON_SYNTAX_COMMAND = """\
python3 -I - <<'__AGENT_SYNTAX__'
import ast, pathlib, sys

problems = []
for path in sorted(pathlib.Path(".").rglob("*.py")):
    if any(part.startswith(".") for part in path.parts):
        continue
    try:
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:
        problems.append("%s:%s: %s" % (path, exc.lineno or 0, exc.msg))
    except (UnicodeDecodeError, OSError):
        continue

for line in problems:
    print(line)
sys.exit(1 if problems else 0)
__AGENT_SYNTAX__
"""

Adapter = Callable[[ProbeResult], VerifyCommand | None]


def _python(probe: ProbeResult) -> VerifyCommand | None:
    """Python 项目：有 pytest 且有 tests 目录/配置时返回 pytest 命令。"""
    if not probe.has("HAS pytest"):
        return None
    if not (
        probe.directory("tests")
        or probe.directory("test")
        or probe.file("pytest.ini")
        or probe.file("tox.ini")
    ):
        return None
    python = _project_python(probe)
    return VerifyCommand(
        command=f"{shlex.quote(python) if python else 'python3'} -m pytest -q",
        adapter="pytest",
        supports_selected=True,
    )


def _cargo(probe: ProbeResult) -> VerifyCommand | None:
    """Rust 项目：存在 Cargo.toml 时用 `cargo test`。"""
    if probe.file("Cargo.toml"):
        return VerifyCommand("cargo test", adapter="cargo")
    return None


def _go(probe: ProbeResult) -> VerifyCommand | None:
    """Go 项目：存在 go.mod 时编译并跑测试。"""
    if probe.file("go.mod"):
        return VerifyCommand(
            "go build ./... && go test ./...", adapter="go"
        )
    return None


def _jest(probe: ProbeResult) -> VerifyCommand | None:
    """Node 项目：本地 bin 中有 jest 时优先用它（支持失败子集重跑）。"""
    if probe.file("package.json") and probe.binary("node_modules/.bin/jest"):
        return VerifyCommand(
            "./node_modules/.bin/jest --ci --silent",
            adapter="jest",
            supports_selected=True,
        )
    return None


def _vitest(probe: ProbeResult) -> VerifyCommand | None:
    """Node 项目：本地 bin 中有 vitest 时用它（支持失败子集重跑）。"""
    if probe.file("package.json") and probe.binary("node_modules/.bin/vitest"):
        return VerifyCommand(
            "./node_modules/.bin/vitest run",
            adapter="vitest",
            supports_selected=True,
        )
    return None


def _maven(probe: ProbeResult) -> VerifyCommand | None:
    """Maven 项目：系统 mvn 优先；仓库内 mvnw 标记为 manifest_derived。"""
    if not probe.file("pom.xml"):
        return None
    if probe.binary("mvn"):
        return VerifyCommand("mvn -q test", adapter="maven")
    if probe.binary("./mvnw"):
        # 仓库内 wrapper 是模型可写文件，自动 verify 不能用。
        return VerifyCommand(
            "./mvnw -q test", adapter="maven", manifest_derived=True
        )
    return None


def _gradle(probe: ProbeResult) -> VerifyCommand | None:
    """Gradle 项目：系统 gradle 优先；仓库内 gradlew 标记为 manifest_derived。"""
    if not (probe.file("build.gradle") or probe.file("build.gradle.kts")):
        return None
    if probe.binary("gradle"):
        return VerifyCommand(
            "gradle test --console=plain", adapter="gradle"
        )
    if probe.binary("./gradlew"):
        return VerifyCommand(
            "./gradlew test --console=plain",
            adapter="gradle",
            manifest_derived=True,
        )
    return None


def _dotnet(probe: ProbeResult) -> VerifyCommand | None:
    """.NET 项目：有 csproj/sln 且装 dotnet 时跑 `dotnet test`。"""
    if not (probe.has("HAS csproj") or probe.has("HAS sln")):
        return None
    if probe.binary("dotnet"):
        return VerifyCommand("dotnet test --nologo", adapter="dotnet")
    return None


def _cmake(probe: ProbeResult) -> VerifyCommand | None:
    """CMake 项目：能配置则 build+ctest；已有 build 目录时直接 ctest。"""
    if probe.file("CMakeLists.txt") and probe.binary("cmake"):
        return VerifyCommand(
            "cmake -S . -B build && cmake --build build && "
            "ctest --test-dir build --output-on-failure",
            adapter="cmake",
        )
    if (
        probe.has("HAS cmake build")
        and probe.binary("ctest")
    ):
        return VerifyCommand(
            "ctest --test-dir build --output-on-failure", adapter="ctest"
        )
    return None


def _npm(probe: ProbeResult) -> VerifyCommand | None:
    """package.json 有 test 脚本时按锁文件选 pnpm/yarn/npm；均源自 manifest。"""
    if not probe.has("NPM test"):
        return None
    if probe.file("pnpm-lock.yaml") and probe.binary("pnpm"):
        return VerifyCommand("pnpm test", adapter="pnpm", manifest_derived=True)
    if probe.file("yarn.lock") and probe.binary("yarn"):
        return VerifyCommand("yarn test", adapter="yarn", manifest_derived=True)
    return VerifyCommand(
        "npm test --silent", adapter="npm", manifest_derived=True
    )


def _make(probe: ProbeResult) -> VerifyCommand | None:
    """Makefile 有 test 目标时用 `make test`；命令来自 manifest。"""
    if probe.has("MAKE test"):
        return VerifyCommand("make test", adapter="make", manifest_derived=True)
    return None


def _typescript_syntax(probe: ProbeResult) -> VerifyCommand | None:
    """无测试时的 TS 语法兜底：本地 tsc `--noEmit`（不产出文件）。"""
    if probe.file("tsconfig.json") and probe.binary("node_modules/.bin/tsc"):
        return VerifyCommand(
            "./node_modules/.bin/tsc --noEmit",
            adapter="tsc",
            kind="syntax",
        )
    return None


def _python_syntax(probe: ProbeResult) -> VerifyCommand | None:
    """最后兜底：有可解析 .py 时只做 ast.parse 语法校验。"""
    if probe.has("HAS python"):
        return VerifyCommand(
            PYTHON_SYNTAX_COMMAND,
            adapter="python-syntax",
            kind="syntax",
        )
    return None


def _project_python(probe: ProbeResult) -> str:
    """取探测到的项目解释器路径（`PY <path>`）；没有返回空串。"""
    # ProbeResult 的 lines 是冻结集合；这里只需要知道有没有项目解释器，
    # 具体路径由 probe 的 PY 行携带。
    for line in probe.lines:
        if line.startswith("PY "):
            return line[3:].strip()
    return ""


# 顺序就是优先级。manifest_derived 的适配器在自动 verify 时会被跳过。
ADAPTERS: tuple[Adapter, ...] = (
    _cargo,
    _go,
    _python,
    _jest,
    _vitest,
    _maven,
    _gradle,
    _dotnet,
    _cmake,
    _npm,
    _make,
    _typescript_syntax,
    _python_syntax,
)
