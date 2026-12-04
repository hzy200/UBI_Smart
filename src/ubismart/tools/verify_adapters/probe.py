"""一次沙箱探测：收集清单文件、目录与可用工具链。

只启动一次 `wsl.exe`。探测结果只描述“有什么”，不决定跑什么；决定由
`adapters.py` 的注册表完成。
"""

from __future__ import annotations

from ubismart.sandbox.wsl_exec import WslSandbox
from ubismart.tools.verify_adapters.base import ProbeResult

PROBE_FILES = (
    "Cargo.toml",
    "go.mod",
    "package.json",
    "pyproject.toml",
    "pytest.ini",
    "tox.ini",
    "setup.cfg",
    "Makefile",
    "pom.xml",
    "mvnw",
    "build.gradle",
    "build.gradle.kts",
    "gradlew",
    "tsconfig.json",
    "CMakeLists.txt",
    "build/CTestTestfile.cmake",
    "pnpm-lock.yaml",
    "yarn.lock",
    "package-lock.json",
)


def probe_script(files: tuple[str, ...] = PROBE_FILES) -> str:
    """生成单次 bash 探测脚本：只报告清单/目录/工具链/源码的存在性。

    文件路径用双引号固定拼接（来自宿主常量，不来自工作区或模型）；输出行
    由 `ProbeResult` 解析。探测本身只读，不执行项目代码。
    """
    quoted = " ".join(f'"{name}"' for name in files)
    return (
        f"for f in {quoted}; do [ -e \"$f\" ] && echo \"FILE $f\"; done; "
        f"[ -d tests ] && echo \"DIR tests\"; "
        f"[ -d test ] && echo \"DIR test\"; "
        # 项目自己的虚拟环境优先；没有才回退系统 python3。
        f"PY=\"\"; for c in .venv/bin/python venv/bin/python env/bin/python; do "
        f"[ -x \"$c\" ] && PY=\"$c\" && break; done; "
        f"[ -n \"$PY\" ] && echo \"PY $PY\"; "
        f"BIN=\"${{PY:-python3}}\"; command -v \"$BIN\" >/dev/null "
        # -I 隔离 cwd/PYTHONPATH/用户 site：工作区里的 pytest.py 不能被导入执行。
        f"&& \"$BIN\" -I -c 'import pytest' 2>/dev/null "
        f"&& echo \"HAS pytest\"; "
        f"[ -f Makefile ] && grep -qE '^test:' Makefile && echo \"MAKE test\"; "
        f"[ -f package.json ] && grep -q '\"test\"' package.json && echo \"NPM test\"; "
        # 生态工具链：只报告存在性，命令文本由适配器固定。
        f"for b in mvn gradle dotnet cmake ctest node npm pnpm yarn; do "
        f"command -v \"$b\" >/dev/null && echo \"BIN $b\"; done; "
        f"for b in jest vitest tsc; do "
        f"[ -x \"node_modules/.bin/$b\" ] && echo \"BIN node_modules/.bin/$b\"; done; "
        f"[ -x mvnw ] && echo \"BIN ./mvnw\"; "
        f"[ -x gradlew ] && echo \"BIN ./gradlew\"; "
        f"find . -maxdepth 2 -name '*.csproj' -print -quit 2>/dev/null "
        f"| grep -q . && echo \"HAS csproj\"; "
        f"find . -maxdepth 2 -name '*.sln' -print -quit 2>/dev/null "
        f"| grep -q . && echo \"HAS sln\"; "
        f"[ -f CMakeLists.txt ] && [ -d build ] && echo \"HAS cmake build\"; "
        # 降级验证的判据：这个项目里有没有可解析的源码
        f"find . -maxdepth 3 -name '*.py' -not -path '*/.*' -print -quit 2>/dev/null "
        f"| grep -q . && echo \"HAS python\""
    )


def probe_workspace(sandbox: WslSandbox, root: str) -> ProbeResult:
    """在工作区根执行一次探测脚本并返回结构化结果。"""
    result = sandbox.run(probe_script(), cwd=root)
    return ProbeResult(result.stdout.splitlines())
