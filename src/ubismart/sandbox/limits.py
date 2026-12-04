"""沙箱资源限制。

两层防护：

1. **沙箱内 `ulimit`** —— 限制 CPU 时间、单文件大小、进程数、地址空间。
   在目标进程真正所在的命名空间里生效，`--` 之外的任何写法都绕不过去。
2. **沙箱内 `timeout`** —— 外层 subprocess 超时只能杀掉 `wsl.exe`，
   Linux 侧的子进程未必跟着走。在沙箱内再套一层 `timeout`，
   超时就能确定性地清理掉整条命令。

`timeout` 触发的超时返回退出码 124（约定值），`WslSandbox` 据此判定 timed_out。
"""

from __future__ import annotations

from dataclasses import dataclass

# GNU coreutils 的 timeout 在超时时返回这个码
TIMEOUT_EXIT_CODE = 124
# 超时后留给进程收尾、再由 KILL 兜底的秒数
KILL_AFTER_SECONDS = 5


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    """0 表示不限制。默认只开 CPU / 文件大小 / 进程数。

    内存（`ulimit -v`）默认关闭：JVM、Node、编译器动辄索取远超实际使用的
    虚拟地址空间，贸然开启会把正常构建直接打死。
    """

    # 各字段单位相异，注释写明，避免把内存 MB 与文件 MB 混用。
    cpu_seconds: int = 600   # `ulimit -t`：整条命令可消耗的 CPU 秒数
    memory_mb: int = 0       # `ulimit -v`：虚拟地址空间上限（MB），默认关
    max_file_mb: int = 512   # `ulimit -f`：单个文件大小上限（MB）
    max_processes: int = 1024  # `ulimit -u`：进程/线程数上限

    @property
    def enabled(self) -> bool:
        """是否至少启用了一项限制；全为 0 时不生成任何 preamble。"""
        return any((self.cpu_seconds, self.memory_mb, self.max_file_mb, self.max_processes))

    def ulimit_preamble(self) -> str:
        """生成 ulimit 设置片段。

        单项设置失败（例如文件系统不支持）不应让整条命令失败，
        因此每项单独容错；但整体仍用 `|| true` 兜底。
        """
        if not self.enabled:
            return ""

        # 每个 ulimit 都单独吞掉 stderr：某些文件系统/内核不支持某项限制时，
        # 不能让整条命令在 preamble 阶段就失败；失败项只是不生效。
        flags: list[str] = []
        if self.cpu_seconds > 0:
            flags.append(f"ulimit -t {self.cpu_seconds} 2>/dev/null")
        if self.memory_mb > 0:
            flags.append(f"ulimit -v {self.memory_mb * 1024} 2>/dev/null")
        if self.max_file_mb > 0:
            flags.append(f"ulimit -f {self.max_file_mb * 1024} 2>/dev/null")
        if self.max_processes > 0:
            flags.append(f"ulimit -u {self.max_processes} 2>/dev/null")

        return " ; ".join(flags)


# 内层脚本经 heredoc 传给 `bash -s`，**不能走 argv**。
# 单条 argv 有内核硬上限 MAX_ARG_STRLEN（Linux 上 128 KiB），超出即
# `Argument list too long`（exit 126）。而宿主会往脚本里内联大块 payload：
# `fs.write_text` 把整份内容 base64 后直接写进脚本，膨胀 4/3 —— 于是
# `bash -c <body>` 形式下内容超过约 96 KB 就必然失败，而读上限却宣称 2 MB。
_HEREDOC_DELIMITER = "__AGENT_SCRIPT_EOF__"


def _heredoc_delimiter(body: str) -> str:
    """挑一个不会与脚本体撞行的 heredoc 结束标记。"""
    delimiter = _HEREDOC_DELIMITER
    while delimiter in body:
        delimiter += "_"
    return delimiter


def wrap_with_limits(
    script: str,
    *,
    limits: ResourceLimits,
    wall_seconds: int | None,
) -> str:
    """把命令包上资源限制与超时。

    生成顺序是 `ulimit…; timeout … bash -s <<EOF`：先由内层 shell 设置
    资源上限，再由内层 `timeout` 到点发 TERM、宽限后 KILL。外层 subprocess
    超时只能杀 `wsl.exe`，Linux 子进程未必跟着走，所以真正的清理必须在这里。

    内层用 `bash -s` + heredoc 而不是 `bash -c`：脚本体改经 **stdin** 传递，
    既绕开 argv 的长度上限，也顺带保持「脚本体不被外层 shell 二次解释」这条性质
    （heredoc 内容一律按字面量处理）。
    """
    body = script
    if wall_seconds and wall_seconds > 0:
        delimiter = _heredoc_delimiter(body)
        body = (
            f"timeout --kill-after={KILL_AFTER_SECONDS} {wall_seconds} "
            f"bash -s <<'{delimiter}'\n{body}\n{delimiter}"
        )

    # ulimit 放在 timeout 之前：让限制覆盖 timeout 及其启动的整棵子进程树。
    preamble = limits.ulimit_preamble()
    return f"{preamble}\n{body}" if preamble else body
