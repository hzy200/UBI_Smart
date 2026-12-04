"""秘密文件读保护：文件工具与检索工具都不能把内容带进上下文。"""

from __future__ import annotations

from ubismart.config import Settings
from ubismart.sandbox.fs import FileStat, SandboxFs, SandboxFsError
from ubismart.sandbox.wsl_exec import ExecResult
from ubismart.tools.artifacts import unpack
from ubismart.tools.files import build_file_tools
from ubismart.tools.search import SEARCH_CODE, build_search_tools
from ubismart.tools.shell import build_shell_tool


class _NoExecSandbox:
    """断言任何沙箱命令都不应被触发的假沙箱。"""
    def run(self, *args, **kwargs):  # noqa: ANN002, ANN003
        """直接抛错，证明受保护路径在 I/O 前就被拦截。"""
        raise AssertionError("受保护路径不应触发任何沙箱命令")


def test_file_read_rejects_secret_files_before_io() -> None:
    """读取 .env 时应在任何 I/O 之前被拒绝。"""
    settings = Settings(_env_file=None, wsl_workspace="/ws")
    tools = build_file_tools(
        settings, _NoExecSandbox(), allow_write=False  # type: ignore[arg-type]
    )
    read = next(tool for tool in tools if tool.name == "file_read")

    _text, artifact = unpack(
        read.invoke({"path": ".env", "reason": "看看配置"})
    )

    assert artifact is not None
    assert artifact["rejected"] is True
    assert artifact["ok"] is False


def test_file_read_rejects_a_symlink_to_a_secret(monkeypatch) -> None:
    """词法路径是 safe.txt，但 realpath 指向 .env：必须拒绝。"""
    settings = Settings(_env_file=None, wsl_workspace="/ws")
    monkeypatch.setattr(
        SandboxFs,
        "stat",
        lambda self, path: FileStat(
            exists=True, is_file=True, size=10, real_path="/ws/.env"
        ),
    )
    monkeypatch.setattr(
        SandboxFs,
        "read_text",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("不应读取受保护的真实目标")
        ),
    )
    tools = build_file_tools(
        settings, _NoExecSandbox(), allow_write=False  # type: ignore[arg-type]
    )
    read = next(tool for tool in tools if tool.name == "file_read")

    _text, artifact = unpack(
        read.invoke({"path": "safe.txt", "reason": "看链接"})
    )

    assert artifact is not None
    assert artifact["rejected"] is True


def test_file_read_refuses_when_the_real_path_is_unknown(monkeypatch) -> None:
    """stat 拿不到 realpath 时必须拒绝，而不是"当成没链接继续读"。

    realpath 是链接绕过保护的**唯一**依据；沙箱探活超时、脚本被掐断、输出
    无法解析都表现为 stat 抛错，后果与"绕过保护"一样：未经 realpath 校验的
    内容直接进模型上下文。所以这里 fail-closed，同时计一次静默失败。
    """
    settings = Settings(_env_file=None, wsl_workspace="/ws")
    monkeypatch.setattr(
        SandboxFs,
        "stat",
        lambda self, path: (_ for _ in ()).throw(
            SandboxFsError("无法读取文件状态：wsl.exe 超时")
        ),
    )
    monkeypatch.setattr(
        SandboxFs,
        "read_text",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("stat 失败后不应再读文件")
        ),
    )
    tools = build_file_tools(
        settings, _NoExecSandbox(), allow_write=False  # type: ignore[arg-type]
    )
    read = next(tool for tool in tools if tool.name == "file_read")

    text, artifact = unpack(
        read.invoke({"path": "safe.txt", "reason": "看链接"})
    )

    assert artifact is not None
    assert artifact["rejected"] is True
    assert "无法解析文件的真实路径" in text


class _SearchSandbox:
    """模拟 rg 缺失时回退 grep，并伪造包含秘密路径的输出。"""
    def run(self, command, *, cwd=None, timeout=None, capture_limit=None):  # noqa: ANN001
        """rg 探测失败，实际检索返回含 .env 的混合结果。"""
        if command.startswith("command -v rg"):
            return ExecResult(
                command=command, exit_code=1, stdout="", stderr="", duration_ms=1
            )
        return ExecResult(
            command=command,
            exit_code=0,
            stdout=".env:1:SECRET\na.py:1:ok\n",
            stderr="",
            duration_ms=1,
        )


def test_search_filters_secret_paths_from_output() -> None:
    """检索结果中的秘密路径行必须被过滤掉。"""
    settings = Settings(_env_file=None, wsl_workspace="/ws")
    tools = build_search_tools(
        settings, _SearchSandbox()  # type: ignore[arg-type]
    )
    search = next(tool for tool in tools if tool.name == SEARCH_CODE)

    text, _artifact = unpack(
        search.invoke({"pattern": "SECRET", "reason": "搜索"})
    )

    assert "a.py:1:ok" in text
    assert ".env:1:SECRET" not in text


def test_file_read_redacts_content_level_secrets(monkeypatch) -> None:
    """路径规则覆盖不到的配置（如 database.yml）也要在回灌前脱敏。"""
    settings = Settings(_env_file=None, wsl_workspace="/ws")
    monkeypatch.setattr(
        SandboxFs,
        "stat",
        lambda self, path: FileStat(
            exists=True,
            is_file=True,
            size=80,
            real_path="/ws/config/database.yml",
        ),
    )
    monkeypatch.setattr(
        SandboxFs,
        "read_text",
        lambda *args, **kwargs: (
            'production:\n  password: "hunter2hunter2"\n'
        ),
    )
    tools = build_file_tools(
        settings, _NoExecSandbox(), allow_write=False  # type: ignore[arg-type]
    )
    read = next(tool for tool in tools if tool.name == "file_read")

    text, artifact = unpack(
        read.invoke({"path": "config/database.yml", "reason": "看配置"})
    )

    assert artifact is not None and artifact["ok"] is True
    assert "hunter2hunter2" not in text
    assert "[REDACTED:assigned_secret]" in text


class _SecretOutputSandbox:
    """返回含数据库连接串的 shell 输出桩。"""
    def run(self, command, *, cwd=None, timeout=None, capture_limit=None):  # noqa: ANN001
        """固定返回带明文秘密的 stdout。"""
        return ExecResult(
            command=command,
            exit_code=0,
            stdout="DATABASE_URL=postgres://app:hunter2hunter2@db/app\n",
            stderr="",
            duration_ms=1,
        )


def test_shell_output_is_redacted_before_the_model_sees_it() -> None:
    """shell 输出应在进入模型前脱敏为 db_url。"""
    settings = Settings(_env_file=None, wsl_workspace="/ws")
    tool = build_shell_tool(
        settings, _SecretOutputSandbox()  # type: ignore[arg-type]
    )

    text, _artifact = unpack(
        tool.invoke({"command": "cat deploy.log", "reason": "看日志"})
    )

    assert "hunter2hunter2" not in text
    assert "[REDACTED:db_url]" in text


class _SecretSearchSandbox:
    """返回含明文密码的检索输出桩。"""
    def run(self, command, *, cwd=None, timeout=None, capture_limit=None):  # noqa: ANN001
        """rg 不可用并以含密码的行作为检索结果。"""
        if command.startswith("command -v rg"):
            return ExecResult(
                command=command, exit_code=1, stdout="", stderr="", duration_ms=1
            )
        return ExecResult(
            command=command,
            exit_code=0,
            stdout='config/app.yml:3:password = "hunter2hunter2"\n',
            stderr="",
            duration_ms=1,
        )


def test_search_output_is_redacted_before_the_model_sees_it() -> None:
    """检索输出应在进入模型前脱敏为 assigned_secret。"""
    settings = Settings(_env_file=None, wsl_workspace="/ws")
    tools = build_search_tools(
        settings, _SecretSearchSandbox()  # type: ignore[arg-type]
    )
    search = next(tool for tool in tools if tool.name == SEARCH_CODE)

    text, _artifact = unpack(
        search.invoke({"pattern": "password", "reason": "搜索配置"})
    )

    assert "hunter2hunter2" not in text
    assert "[REDACTED:assigned_secret]" in text
