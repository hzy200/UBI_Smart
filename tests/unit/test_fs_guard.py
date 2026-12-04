"""SandboxFs 的脚本契约与 DATA 语义（不依赖 WSL）。

大文件保护的关键不在 Python 侧的大小比较，而在**沙箱脚本是否读了内容**：
一旦 `_stat_script` 无条件 `base64`，整份文件就会先物化进内存，Python 再拒也没用。
所以这里直接钉住脚本契约与 `_parse_stat` 对「空内容 / 无内容」的区分。
"""

from __future__ import annotations

import base64

import pytest

from ubismart.sandbox.fs import (
    SandboxFs,
    SandboxFsError,
    SandboxFsTooLarge,
    _is_retryable_write_failure,
)
from ubismart.sandbox.pathguard import SandboxPathError
from ubismart.sandbox.wsl_exec import ExecResult

pytestmark = pytest.mark.regression


def _fs() -> SandboxFs:
    # _stat_script / _parse_stat 都不用沙箱，传个占位即可
    """构造只用于脚本生成/解析的 SandboxFs（沙箱传占位）。"""
    return SandboxFs(None, "/ws")  # type: ignore[arg-type]


# ---------------- 写盘：原子替换与忙锁重试 ----------------

class _ScriptedSandbox:
    """前 N 次调用失败、之后成功的假沙箱，用来验证写盘的忙锁重试与语义失败。"""

    def __init__(self, failures: int, stderr: str = "") -> None:
        """记录失败次数与错误文本，并初始化调用/脚本记录。"""
        self.failures = failures
        self.stderr = stderr
        self.calls = 0
        self.scripts: list[str] = []

    def run(self, script: str, *, cwd: str | None = None, timeout: int | None = None):
        """前 N 次返回失败，之后成功，用于验证重试语义。"""
        self.calls += 1
        self.scripts.append(script)
        if self.calls <= self.failures:
            return ExecResult(
                command=script,
                exit_code=1,
                stdout="",
                stderr=self.stderr,
                duration_ms=1,
            )
        return ExecResult(
            command=script, exit_code=0, stdout="", stderr="", duration_ms=1
        )


class _OutputSandbox:
    """按固定输出回应任意脚本，用来钉住脚本契约。"""

    def __init__(
        self, stdout: str = "", *, exit_code: int = 0, stderr: str = ""
    ) -> None:
        """保存固定输出/退出码/错误并初始化脚本记录。"""
        self.stdout = stdout
        self.exit_code = exit_code
        self.stderr = stderr
        self.scripts: list[str] = []

    def run(self, script: str, *, cwd: str | None = None, timeout: int | None = None):
        """记录脚本并返回预置的执行结果。"""
        self.scripts.append(script)
        return ExecResult(
            command=script,
            exit_code=self.exit_code,
            stdout=self.stdout,
            stderr=self.stderr,
            duration_ms=1,
        )


def _fs_with(sandbox: _OutputSandbox) -> SandboxFs:
    """用输出桩构造 SandboxFs 并预设真实根。"""
    fs = SandboxFs(sandbox, "/ws")  # type: ignore[arg-type]
    fs._real_root = "/ws"
    return fs


# ---------------- 目录能力：find_files / mkdir_exclusive / rmdir ----------------


def test_find_files_only_accepts_basenames() -> None:
    """调用方只能限定文件名，不能借它拼出任意 find 表达式。"""
    sandbox = _OutputSandbox("AGENTS.md\nsrc/AGENTS.md\n")
    found = _fs_with(sandbox).find_files(
        ["AGENTS.md", "../evil", "sub/CLAUDE.md"],
        max_depth=4,
        exclude_dirs=[".git", "node_modules"],
    )

    assert found == ["AGENTS.md", "src/AGENTS.md"]
    script = sandbox.scripts[0]
    assert "-name AGENTS.md" in script
    assert "../evil" not in script
    assert "sub/CLAUDE.md" not in script
    assert '-not -path "$real_root/.git/*"' in script
    assert "-maxdepth 4" in script


def test_find_files_reports_missing_root() -> None:
    """根目录不存在时脚本返回专用退出码，Python 侧应抛 SandboxFsError 而非空结果。"""
    sandbox = _OutputSandbox(exit_code=12, stderr="MISSING=1")
    with pytest.raises(SandboxFsError):
        _fs_with(sandbox).find_files(["AGENTS.md"])


def test_mkdir_exclusive_returns_false_when_dir_exists() -> None:
    """抢锁语义：已存在必须报 False，而不是像 `mkdir -p` 那样成功。"""
    sandbox = _OutputSandbox("CREATED=0\n")
    assert _fs_with(sandbox).mkdir_exclusive("/ws/.agent/lock.d") is False


def test_mkdir_exclusive_reports_created() -> None:
    """新建成功时返回 True，脚本以 CREATED=1 回报。"""
    sandbox = _OutputSandbox("CREATED=1\n")
    assert _fs_with(sandbox).mkdir_exclusive("/ws/.agent/lock.d") is True


def test_mkdir_exclusive_rejects_escaped_parent() -> None:
    """父路径经 symlink 逃出工作区时，脚本报 ESCAPED，Python 转成 SandboxPathError。"""
    sandbox = _OutputSandbox(exit_code=9, stderr="ESCAPED=/etc")
    with pytest.raises(SandboxPathError):
        _fs_with(sandbox).mkdir_exclusive("/ws/link/x")


def test_rmdir_refuses_non_directory() -> None:
    """目标不是目录时拒绝删除（脚本报 NOTDIR），避免误删普通文件。"""
    sandbox = _OutputSandbox(exit_code=10, stderr="NOTDIR=/ws/a.txt")
    with pytest.raises(SandboxFsError):
        _fs_with(sandbox).rmdir("/ws/a.txt")


def test_rmdir_never_recurses() -> None:
    """脚本里只能是 `rmdir`，出现 `rm -r` 就等于把递归删除塞进了文件 API。"""
    sandbox = _OutputSandbox()
    assert _fs_with(sandbox).rmdir("/ws/.agent/lock.d") is True
    script = sandbox.scripts[0]
    assert "rmdir -- " in script
    assert "rm -" not in script


def test_stat_carries_mtime() -> None:
    """锁过期判断要用 mtime，别再为它多跑一趟 `stat -c %Y`。"""
    sandbox = _OutputSandbox(
        "EXISTS=1\nFILE=0\nSIZE=0\nMTIME=1700000000\nREAL=/ws/.agent/lock.d\n"
    )
    fs = _fs_with(sandbox)
    info = fs.stat("/ws/.agent/lock.d")
    assert info.mtime == 1700000000.0
    assert "stat -c %Y" in sandbox.scripts[0]


def test_write_uses_a_temp_file_and_atomic_replace() -> None:
    """写盘先写同目录临时文件再 `mv -f` 原子替换，避免半截文件可见。"""
    sandbox = _ScriptedSandbox(failures=0)
    fs = SandboxFs(sandbox, "/ws")  # type: ignore[arg-type]
    fs._real_root = "/ws"

    fs.write_text("/ws/a.py", "x = 1\n")

    script = sandbox.scripts[0]
    assert ".agent-tmp." in script
    assert "mv -f" in script


def test_write_retries_on_busy_file() -> None:
    """遇到 Text file busy 是暂时的，应重试直到成功（前两次失败、第三次成功）。"""
    sandbox = _ScriptedSandbox(
        failures=2, stderr="mv: cannot create regular file: Text file busy"
    )
    fs = SandboxFs(sandbox, "/ws")  # type: ignore[arg-type]
    fs._real_root = "/ws"

    assert fs.write_text("/ws/a.py", "x") == 1
    assert sandbox.calls == 3


def test_write_does_not_retry_a_semantic_failure() -> None:
    """权限拒绝属于语义失败，重试无意义，只调用一次就抛错。"""
    sandbox = _ScriptedSandbox(
        failures=1, stderr="mv: Permission denied"
    )
    fs = SandboxFs(sandbox, "/ws")  # type: ignore[arg-type]
    fs._real_root = "/ws"

    with pytest.raises(SandboxFsError):
        fs.write_text("/ws/a.py", "x")

    assert sandbox.calls == 1


def test_busy_error_detection_is_case_insensitive() -> None:
    """忙锁识别忽略大小写，且不能把“找不到文件”等错误误判为可重试。"""
    assert _is_retryable_write_failure("TEXT FILE BUSY")
    assert _is_retryable_write_failure("Device or resource busy")
    assert not _is_retryable_write_failure("No such file or directory")


# ---------------- 脚本契约：超限不读 ----------------

def test_stat_script_guards_data_by_size() -> None:
    """给了上限时，脚本必须带大小守卫，否则会把大文件整份读出来。"""
    script = _fs()._stat_script("/ws/big.bin", include_data=True, max_bytes=1000)
    assert '[ "$size" -le 1000 ]' in script
    assert "base64" in script


def test_stat_script_without_limit_reads_unconditionally() -> None:
    """没给上限时保持原行为：只要不是超大内容就直接读。"""
    script = _fs()._stat_script("/ws/small.txt", include_data=True)
    assert "base64" in script
    assert '[ "$size" -le' not in script


def test_stat_script_without_data_has_no_base64() -> None:
    """只要元信息（include_data=False）时脚本不应含 base64，避免多余读取。"""
    script = _fs()._stat_script("/ws/x", include_data=False, max_bytes=1000)
    assert "base64" not in script


# ---------------- DATA 语义：空文件 ≠ 无内容 ----------------

def _stdout(*, size: int, data_line: str | None) -> str:
    """拼出 stat 解析所需的固定字段，可附加 DATA 行。"""
    lines = ["EXISTS=1", "FILE=1", f"SIZE={size}", "REAL=/ws/x"]
    if data_line is not None:
        lines.append(data_line)
    return "\n".join(lines) + "\n"


def test_parse_stat_empty_file_yields_empty_bytes() -> None:
    """空文件必须能被读成 b""，而不是被当成「读失败」。"""
    info, data = SandboxFs._parse_stat(_stdout(size=0, data_line="DATA="))
    assert info.size == 0
    assert data == b""


def test_parse_stat_missing_data_yields_none() -> None:
    """没有 DATA 行（文件不存在 / 非普通文件 / 超限未读）→ None。"""
    # 空文件之外，超限时脚本不输出 DATA，这里用 SIZE 大且无 DATA 行模拟
    info, data = SandboxFs._parse_stat(_stdout(size=10_000_000, data_line=None))
    assert info.size == 10_000_000
    assert data is None


def test_parse_stat_non_empty_decodes() -> None:
    """非空文件的 DATA 行是 base64，解码后应还原原始字节（含 UTF-8 中文）。"""
    payload = base64.b64encode("你好".encode()).decode()
    _, data = SandboxFs._parse_stat(_stdout(size=6, data_line=f"DATA={payload}"))
    assert data == "你好".encode()


# ---------------- lexical：零 I/O 的词法归一化 ----------------


def test_lexical_expands_a_relative_path_against_the_workspace() -> None:
    """相对路径在工作区根下展开；绝对路径原样返回。"""
    fs = _fs()
    assert fs.lexical("src/a.py") == "/ws/src/a.py"
    assert fs.lexical("/ws/src/a.py") == "/ws/src/a.py"


def test_lexical_rejects_escapes_without_asking_the_sandbox() -> None:
    """越界路径在 Python 侧就被挡下 —— `lexical` 不该产生任何进程启动。

    传 None 当沙箱：只要它真发了命令，这里就会以 AttributeError 炸掉，
    而不是静默地多跑一趟 wsl.exe。
    """
    fs = _fs()
    with pytest.raises(SandboxPathError):
        fs.lexical("../etc/passwd")
    with pytest.raises(SandboxPathError):
        fs.lexical("/etc/passwd")


# ---------------- 超限是可区分的失败类型 ----------------


class _StubSandbox:
    """只回答 stat 脚本的假沙箱：`read_bytes` 的其他分支用不到真 WSL。"""

    def __init__(self, stdout: str) -> None:
        """保存 stat 输出并清零运行次数。"""
        self.stdout = stdout
        self.runs = 0

    def run(self, command: str, *, cwd: str | None = None, timeout: int | None = None):
        """回答 realpath 查询或返回预置 stat 输出。"""
        from ubismart.sandbox.wsl_exec import ExecResult

        self.runs += 1
        # real_root 那条命令回答工作区自身路径
        out = "/ws" if command.startswith("realpath") else self.stdout
        return ExecResult(command=command, exit_code=0, stdout=out, stderr="", duration_ms=0)


def _read_with(stdout: str, *, max_bytes: int) -> None:
    """用桩沙箱按指定上限调用 read_bytes，供超限断言。"""
    SandboxFs(_StubSandbox(stdout), "/ws").read_bytes("/ws/x", max_bytes=max_bytes)


def test_oversized_read_raises_a_distinguishable_error() -> None:
    """「文件过大」必须能被单独认出来 —— 只有它有退路（file_read 的 offset/limit）。

    曾经所有失败都拼同一句提示，文件不存在时也让人去分段读。
    """
    assert issubclass(SandboxFsTooLarge, SandboxFsError)
    with pytest.raises(SandboxFsTooLarge):
        _read_with("EXISTS=1\nFILE=1\nSIZE=9999\nREAL=/ws/x\n", max_bytes=10)


def test_other_read_failures_are_not_reported_as_oversized() -> None:
    """文件不存在 / 非普通文件不能带上「可以分段读」的暗示。"""
    for stdout in (
        "EXISTS=0\nFILE=0\nSIZE=0\nREAL=/ws/x\n",
        "EXISTS=1\nFILE=0\nSIZE=0\nREAL=/ws/x\n",
    ):
        with pytest.raises(SandboxFsError) as excinfo:
            _read_with(stdout, max_bytes=10)
        assert not isinstance(excinfo.value, SandboxFsTooLarge)


def test_rename_rejects_paths_outside_the_workspace() -> None:
    """源或目标越界都应在 Python 侧被拦下，根本不会启动沙箱进程。"""
    with pytest.raises(SandboxPathError):
        SandboxFs(None, "/ws").rename(  # type: ignore[arg-type]
            "../outside", "/ws/inside"
        )
    with pytest.raises(SandboxPathError):
        SandboxFs(None, "/ws").rename(  # type: ignore[arg-type]
            "/ws/inside", "/outside/target"
        )


def test_rename_runs_realpath_checked_mv() -> None:
    """rename 脚本先 realpath 校验再 `mv -f`，并处理 ESCAPED 回报。"""
    sandbox = _OutputSandbox("")
    _fs_with(sandbox).rename("/ws/stage/chunks", "/ws/items/chunks")
    script = sandbox.scripts[0]
    assert 'realpath -m -- "$src"' in script
    assert 'mv -f -- "$src_real" "$dst"' in script
    assert "ESCAPED=" in script


def test_rename_rejects_a_symlink_escape_found_inside_the_sandbox() -> None:
    """沙箱内 realpath 解析出逃逸目标时，脚本报 ESCAPED，Python 侧拒绝。"""
    sandbox = _OutputSandbox(
        "", exit_code=9, stderr="ESCAPED=/outside/target"
    )
    with pytest.raises(SandboxPathError):
        _fs_with(sandbox).rename("/ws/stage/chunks", "/ws/items/chunks")


def test_rename_other_failures_are_fs_errors() -> None:
    """非越界的普通失败（如权限）应归为一般 SandboxFsError，而非路径错误。"""
    sandbox = _OutputSandbox("", exit_code=11, stderr="mv: denied")
    with pytest.raises(SandboxFsError):
        _fs_with(sandbox).rename("/ws/stage/chunks", "/ws/items/chunks")
