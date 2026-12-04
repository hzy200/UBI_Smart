"""命令安全分级。

判定权完全在宿主，不依赖 LLM 的自我申报。复合命令按段分类取最高级别；
解析失败或无法识别的一律降级为 MUTATE（需要人工确认），而不是放行。

命令 L0–L4 语义（当前实现 L0–L3，L4 环境变更仍在规划）：

- **L0 只读**：自动执行；
- **L1 低风险写**：需 `--write` 一次性授权，之后自动执行并审计；
- **L2 变更性**：默认挂起等人工确认，`approval_mode=approve` 可自动放行；
- **L3 危险**：始终人工确认，`approve` 与 `AGENT_ALLOW_RULES` 都不能覆盖；
- **L4 环境变更**（规划）：安装、写系统目录、改 PATH、注册服务、UAC 提权，
  永不被自动批准规则放行。

除了「命令名」的风险，还要看「参数是否越界」：`cat` 是只读命令，但
`cat ~/.ssh/id_rsa` 会把工作区外的私钥读走。因此对本来会直接放行（L0/L1）
的命令再查一层，出现命令替换/变量展开、工作区外路径、或 `find -exec`
就升级到 L2/L3，交人工确认。这是**词法级 best-effort 防线，不是内核级隔离** ——
编码、变量、间接执行与新变体都能绕过；T2（防主动越狱）必须由 OS 隔离
（bwrap）兜底，当前默认 off。
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
import shlex
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from ubismart.identity.access import (
    ACCESS_READ_ONLY,
    ACCESS_WRITE_ASK,
    ACCESS_WRITE_AUTO,
)
from ubismart.security.read_policy import (
    is_protected_read_path,
    might_reference_secret,
)


class CommandLevel(IntEnum):
    """命令风险等级（L0–L3），数值越大越危险。

    L4 环境变更尚未建模成枚举值：规划中的语义是安装/写系统目录/改 PATH/
    注册服务/UAC 提权，永不被自动批准规则放行。当前遇到这些能力时按
    L3 处理（或直接拒绝），不要为了“补全编号”而把它降级。
    """

    READ = 0        # L0 只读，自动执行
    LOW_WRITE = 1   # L1 低风险写，--write 预授权后自动执行 + 审计
    MUTATE = 2      # L2 变更性操作，默认需要用户确认
    DANGER = 3      # L3 危险操作，始终人工确认（approve 不能覆盖）

    @property
    def label(self) -> str:
        """面向用户/日志的中文等级名。"""
        return {
            CommandLevel.READ: "L0 只读",
            CommandLevel.LOW_WRITE: "L1 低风险写",
            CommandLevel.MUTATE: "L2 变更性",
            CommandLevel.DANGER: "L3 危险",
        }[self]


@dataclass(frozen=True, slots=True)
class Verdict:
    """一条命令（或其中一个片段）的分级结论。

    `reason` 会进入审批界面与审计，必须说明“为什么”；`segment` 是触发
    最高风险等级的具体片段，便于用户定位复合命令中的危险部分。
    """

    level: CommandLevel
    reason: str
    segment: str = ""

    @property
    def auto_allowed(self) -> bool:
        """是否可跳过人工确认。"""
        return self.level <= CommandLevel.LOW_WRITE


# --------------------------------------------------------------------------
# 会话策略：把风险等级翻译成「放行 / 询问 / 拒绝」
# --------------------------------------------------------------------------

AUTO = "auto"          # 直接执行
ASK = "ask"            # 挂起，等人工确认
DENY = "deny"          # 直接拒绝

APPROVED = "approved"  # 人工确认通过（approval_gate 写入）
DENIED = "denied"      # 人工拒绝

APPROVAL_ASK = "ask"
APPROVAL_APPROVE = "approve"
APPROVAL_DENY = "deny"

# 只读模式下即使工具被标成 READ，也不能运行：shell 是任意命令入口，
# git/deps/tests 会启动进程或执行项目代码。宿主侧的纯解析/检索工具不在此列。
_READ_ONLY_EXECUTION_TOOLS = frozenset(
    {
        "shell_exec",
        "run_tests",
        "git_status",
        "git_diff",
        "git_log",
        "git_add",
        "git_commit",
        "deps_list",
        "deps_install",
        # LSP 是外部进程；只读模式不允许启动。
        "code_intel",
    }
)


def parse_allow_rules(text: str) -> frozenset[str]:
    """解析 `tool:glob,tool:glob` 形式的持久放行规则。"""
    return frozenset(
        item.strip() for item in str(text or "").split(",") if item.strip()
    )


@dataclass(frozen=True, slots=True)
class SessionPolicy:
    """一次会话的授权范围。

    刻意不做成全局单例：策略必须是图的显式输入，否则「谁批的」就说不清楚，
    审计也无从追溯。

    `allow_rules` 是显式配置的持久放行规则（`tool:glob`）。它只覆盖
    **L2 询问**，不能绕过 L3/DANGER 或 `approval_mode=deny`。

    `approval_mode=approve` 只自动放行 L2；**L3 永远要求人工确认**。危险命令
    的唯一硬闸不能交给一个通用的“自动批准”开关。
    """

    allow_write: bool = False
    approval_mode: str = APPROVAL_ASK
    allow_rules: frozenset[str] = frozenset()
    # 会话配置里追加的秘密 glob；只影响 shell 命令的“显式引用升级”判断。
    read_deny_globs: str = ""
    # 用于对少数工具做 profile 相关分级（如 memory_save 在不可信环境升级）。
    security_profile: str = "local"
    # 空串 = 旧语义；GUI/Web 显式传 read_only / write_ask / write_auto。
    access_mode: str = ""
    # 显式网络实验档（RFC-0013 P3）；None = 原策略，不改变任何分级。
    lab_network: Any | None = None

    def decide(self, level: CommandLevel) -> str:
        """把等级翻译成 `auto` / `ask` / `deny`。

        优先级：`deny` 模式 > 会话 `access_mode` > 旧 `--write` 语义 >
        `approval_mode`。L3 在任何路径下都不会被自动放行（deny 直接拒绝，
        其余模式至少 ASK）。
        """
        # deny 是最高优先级：除只读外一律拒绝，不能被 write 模式绕过。
        if self.approval_mode == APPROVAL_DENY and level > CommandLevel.READ:
            return DENY

        if self.access_mode == ACCESS_READ_ONLY:
            return AUTO if level <= CommandLevel.READ else DENY

        if self.access_mode == ACCESS_WRITE_ASK:
            return AUTO if level <= CommandLevel.READ else ASK

        if self.access_mode == ACCESS_WRITE_AUTO:
            if level <= CommandLevel.READ:
                return AUTO
            if level == CommandLevel.LOW_WRITE:
                return AUTO
            if level >= CommandLevel.DANGER:
                return ASK
            return AUTO if self.approval_mode == APPROVAL_APPROVE else ASK

        if level <= CommandLevel.READ:
            return AUTO

        if level == CommandLevel.LOW_WRITE:
            # 旧语义：L1 由 --write 一次性授权，不逐条询问
            return AUTO if self.allow_write else DENY

        # L3 是唯一不可被“自动批准”覆盖的等级：即使 approval_mode=approve，
        # 也要挂起等人工确认（deny 模式仍然直接拒绝）。
        if level >= CommandLevel.DANGER:
            return DENY if self.approval_mode == APPROVAL_DENY else ASK

        # L2
        if self.approval_mode == APPROVAL_APPROVE:
            return AUTO
        if self.approval_mode == APPROVAL_DENY:
            return DENY
        return ASK

    def _rule_matches(self, tool: str, args: dict[str, Any]) -> bool:
        """判断持久放行规则是否覆盖这次调用。

        只取 path/command/cwd/reason 中的一个值做 fnmatch；工具名必须精确
        匹配（或 `*`）。规则是显式配置，不来自模型。"""
        value = str(
            args.get("path")
            or args.get("command")
            or args.get("cwd")
            or args.get("reason")
            or ""
        )
        if not value:
            return False
        for rule in self.allow_rules:
            rule_tool, sep, pattern = rule.partition(":")
            if not sep or not pattern:
                continue
            if rule_tool not in {"*", tool}:
                continue
            if fnmatch.fnmatchcase(value, pattern):
                return True
        return False

    def decide_call(
        self, tool: str, args: dict[str, Any], level: CommandLevel
    ) -> str:
        """按具体调用判定；持久规则只影响原本需要 ASK 的 L2 调用。"""
        # 严格只读：拒绝一切“运行”类工具，哪怕命令本身被分级为 L0。
        # 这条判定在工具级而不是等级级，因为 `git_status` / `deps_list`
        # 的等级是 READ，但它们仍会启动进程。
        if (
            self.access_mode == ACCESS_READ_ONLY
            and tool in _READ_ONLY_EXECUTION_TOOLS
        ):
            return DENY
        decision = self.decide(level)
        if (
            decision == ASK
            and level == CommandLevel.MUTATE
            and self._rule_matches(tool, args)
        ):
            return AUTO
        return decision


# --------------------------------------------------------------------------
# 白名单
# --------------------------------------------------------------------------

READ_ONLY_COMMANDS = frozenset({
    "ls", "cat", "head", "tail", "pwd", "echo", "wc", "find", "grep", "rg",
    "file", "stat", "du", "tree", "which", "date",
    "sort", "uniq", "cut", "tr", "basename", "dirname", "realpath", "readlink",
    "diff", "cmp", "comm", "jq", "yq", "xxd", "od", "md5sum", "sha256sum",
    "type",
})

# 直接输出进程环境：即使子进程已用 `env -i` 清空，也把它当作必须人工确认的
# 敏感操作（approve 模式也不能自动放行）—— 环境里可能有 CI 注入的凭据。
SENSITIVE_OUTPUT_COMMANDS = frozenset({"printenv", "env"})

# 读取本机系统/网络指纹：命令本身没有副作用，但会暴露主机名、IP、内核、
# 用户、CPU/内存/磁盘布局。隐私保护要求这些**即使只读也必须人工确认**，
# 因此按 L3 处理 —— L2 会在 `approval_mode=approve` 下被自动放行。
# 与 `printenv`/`env` 同一档：只读 ≠ 无隐私风险。
SENSITIVE_INFO_COMMANDS = frozenset({
    "whoami", "id", "uname", "hostname", "nproc", "free", "df",
})

# 递归检索里出现这些词，很可能是在找凭据/密码：升级到人工确认，
# 引导模型改用会过滤秘密文件的 search_code。
_SECRET_SEARCH_RE = re.compile(
    r"(?i)password|passwd|secret|token|api[_-]?key|credential|private[_-]?key"
)

# 故意不含 cp / ln / mv：它们能覆盖或替换文件，会绕过文件工具的
# 精确替换、diff 与写前备份。这类操作走 file_* 工具，或降级为 L2 等人工确认。
LOW_WRITE_COMMANDS = frozenset({
    "mkdir", "touch", "sed",
})

# 已知的变更性命令：显式登记后保持 L2（默认 ask；approve 可自动放行）。
# 未登记的命令一律 L3，所以这里只放常见、语义明确的构建/依赖/测试入口；
# `python`、`node`、`bash` 这类可执行任意代码的解释器不在此列。
MUTATE_COMMANDS = frozenset({
    "pip", "pip3", "uv", "poetry", "pipenv", "conda",
    "npm", "pnpm", "yarn", "make", "cmake", "ninja",
    "pytest", "tox", "nox", "cargo", "go", "dotnet",
    "mvn", "gradle", "composer", "bundle", "gem",
    "ruff", "eslint", "prettier", "tsc",
})

# git 子命令分级。config / remote / branch / tag / stash 同时有读写形式，
# 不能整命令按 READ 放行，见 `_classify_git` 里的逐参数判定。
GIT_READ_SUBCOMMANDS = frozenset({
    "status", "log", "diff", "show", "rev-parse", "ls-files", "blame",
    "describe", "shortlog", "whatchanged",
})
# restore 会丢弃工作区改动，和 checkout 一样需要人工确认；不放在 L1。
GIT_LOW_WRITE_SUBCOMMANDS = frozenset({"add", "init", "fetch"})
GIT_DANGER_SUBCOMMANDS = frozenset({"clean"})

_READ_GIT_CONFIG_FLAGS = frozenset({
    "--get", "--get-all", "--get-regexp", "--get-color", "--get-colorbool",
    "--list", "-l", "--show-origin", "--show-scope", "--name-only", "-z",
    "--null",
})
_READ_GIT_BRANCH_FLAGS = frozenset({
    "--list", "-l", "-a", "--all", "-r", "--remotes", "-v", "-vv",
    "--verbose", "--show-current", "--contains", "--no-contains", "--merged",
    "--no-merged", "--points-at", "--format", "--sort",
})
_READ_GIT_TAG_FLAGS = frozenset({
    "-l", "--list", "-n", "--contains", "--no-contains", "--merged",
    "--no-merged", "--points-at", "--format", "--sort",
})
_GIT_GLOBAL_OPTS_WITH_VALUE = frozenset({
    "-C", "--git-dir", "--work-tree", "--namespace",
})
_GIT_GLOBAL_OPTS = frozenset({
    "-p", "--paginate", "--no-pager", "--bare", "--literal-pathspecs",
    "--no-optional-locks",
})
_UNSAFE_ENV_VARS = frozenset({
    "PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "BASH_ENV", "ENV",
    "PYTHONPATH", "PYTHONSTARTUP", "NODE_OPTIONS", "PERL5OPT", "RUBYOPT",
})

# --------------------------------------------------------------------------
# 危险模式（对原始命令全文匹配，可捕获命令替换 $(...) 与反引号内的内容）
# --------------------------------------------------------------------------

_RM = r"\brm\b"
DANGER_PATTERNS: tuple[tuple[str, str], ...] = (
    (rf"{_RM}\s+(-[a-zA-Z]+\s+)*-[a-zA-Z]*[rR][a-zA-Z]*f", "递归强制删除"),
    (rf"{_RM}\s+(-[a-zA-Z]+\s+)*-[a-zA-Z]*f[a-zA-Z]*[rR]", "递归强制删除"),
    (rf"{_RM}\s+(-\S+\s+)*/(\s|$)", "删除根目录"),
    (rf"{_RM}\s+(-\S+\s+)*(~|\$HOME)", "删除家目录"),
    (rf"{_RM}\s+(-\S+\s+)*\*", "通配符删除"),
    (r"\b(mkfs|mke2fs|fdisk|parted)\b", "磁盘格式化/分区操作"),
    (r"\bdd\b[^\n]*\bof\s*=\s*/dev/", "向块设备直写"),
    (r">\s*/dev/(sd|nvme|hd|vd)", "覆写块设备"),
    (r"\bsudo\b|\bsu\s+-|\bdoas\b", "提权"),
    (r"\b(shutdown|reboot|halt|poweroff|init\s+0)\b", "关机/重启"),
    (r"\bchmod\s+(-[a-zA-Z]+\s+)*(777|a\+rwx)\s+/(\s|$)", "放开根目录权限"),
    (r"\bchown\s+-[a-zA-Z]*R[a-zA-Z]*\s+\S+\s+/(\s|$)", "递归改根目录属主"),
    (r"\bpasswd\b|\buseradd\b|\buserdel\b|\busermod\b|\bgroupadd\b", "账户管理"),
    (r"\biptables\b|\bnft\b|\bufw\b|\bfirewall-cmd\b", "防火墙规则"),
    (r"\(\s*\)\s*\{.*\|.*&\s*\}\s*;?\s*:", "fork 炸弹"),
    (r"\bgit\s+push\b[^\n]*(--force|-f)\b", "强制推送"),
    (r"\bgit\s+reset\s+--hard\b", "硬重置丢弃改动"),
    (r"\bgit\s+clean\s+-[a-zA-Z]*[fdx]", "清理未跟踪文件"),
    (r"\bgit\s+branch\s+-D\b", "强制删除分支"),
    (r"\bgit\s+filter-branch\b|\bgit\s+reflog\s+delete\b", "重写历史"),
    (r"\b(curl|wget)\b[^\n|]*\|\s*(sudo\s+)?(sh|bash|zsh|python3?)\b", "管道执行远程脚本"),
    (r"\bbase64\s+(-d|--decode)\b[^\n|]*\|\s*(sh|bash)", "解码后执行"),
    (r"\beval\b|\bsource\s+/dev/stdin\b", "动态求值执行"),
    (r"\bnc\b[^\n]*\s-[a-zA-Z]*e\b|\bncat\b[^\n]*--exec\b", "反弹 shell"),
    (r"\bhistory\s+-c\b", "清空命令历史"),
    (r"\bcrontab\b|\bsystemctl\s+(stop|disable|mask)\b", "持久化/停服务"),
    (r"\bfind\b[^\n]*\s-(delete|exec\s+rm)\b", "批量删除"),
    (r"\bxargs\b[^\n]*\brm\b", "批量删除"),
    (r"\b(pkill|killall)\b[^\n]*\s(-9\s+)?(1|init)\b", "杀关键进程"),
    (r"\btruncate\s+-s\s*0\b", "清空文件内容"),
)

_DANGER_RE = tuple((re.compile(p), d) for p, d in DANGER_PATTERNS)

# 无副作用的黑洞重定向，忽略之
_NOOP_REDIRECT_RE = re.compile(r"\d?>>?\s*(/dev/null|&\d)")

_OPERATORS = ("&&", "||", ";", "|", "&", "\n")


def split_segments(command: str) -> list[str]:
    """按 && || ; | & 拆分复合命令，忽略引号内的分隔符。"""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote is not None:
            buf.append(ch)
            if ch == quote and (i == 0 or command[i - 1] != "\\"):
                quote = None
            i += 1
            continue
        # 反斜杠转义的分隔符是普通参数（`find ... -exec ... \;`），
        # 不能当成命令分隔符拆开，否则 `-exec` 判定会失效。
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if command.startswith("&&", i) or command.startswith("||", i):
            segments.append("".join(buf))
            buf = []
            i += 2
            continue
        if ch in ";|&\n":
            segments.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    segments.append("".join(buf))
    return [s.strip() for s in segments if s.strip()]


def _tokens(segment: str) -> list[str]:
    """按 shell 规则切词，并剥掉开头的 `VAR=value` 环境前缀。"""
    try:
        words = shlex.split(segment, posix=True)
    except ValueError:
        return []
    # 跳过 VAR=value 形式的环境变量前缀
    idx = 0
    while idx < len(words) and "=" in words[idx] and not words[idx].startswith("-"):
        idx += 1
    return words[idx:]


# --------------------------------------------------------------------------
# 只读命令的「参数写文件」守卫
#
# 命令名只读不代表参数只读：sort -o、tree -o、yq -i、uniq IN OUT、
# xxd IN OUT、date -s 都会写文件或改系统状态。与 `>` 重定向同级按
# MUTATE 处理（fail-closed），不能留在 L0 被自动放行 —— 否则写模式下
# 既没有审批，也不会置 dirty/清读缓存/跑验证。
# --------------------------------------------------------------------------

def _scan_write_option(
    words: list[str],
    *,
    value_letters: frozenset[str],
    write_letters: frozenset[str],
    write_long: frozenset[str],
) -> str:
    """扫描选项区，返回命中的写选项；没有则返回空串。

    - `--` 之后全是位置参数；
    - 长选项支持 `--opt` 与 `--opt=value`；
    - 短选项簇逐字符展开。带值字母之后的剩余字符（或下一个 token）是该
      选项的值，不能被误当成写选项：`sed -ne 's/a/b/p'` 里的 `i` 是脚本。
    """
    index = 1
    while index < len(words):
        word = words[index]
        if word == "--":
            break
        if word.startswith("--") and len(word) > 2:
            name = word.split("=", 1)[0]
            if name in write_long:
                return name
            index += 1
            continue
        if word.startswith("-") and len(word) > 1:
            cluster = word[1:]
            for position, letter in enumerate(cluster):
                # 先判写：`-o` 既可能是普通选项也可能是带值选项，
                # 写优先才能 fail-closed。
                if letter in write_letters:
                    return f"-{letter}"
                if letter in value_letters:
                    if position == len(cluster) - 1:
                        index += 1
                    break
        index += 1
    return ""


def _positional_operands(
    words: list[str],
    *,
    value_letters: frozenset[str] = frozenset(),
    value_long: frozenset[str] = frozenset(),
) -> list[str]:
    """返回位置参数（跳过选项及其取值）。"""
    operands: list[str] = []
    index = 1
    while index < len(words):
        word = words[index]
        if word == "--":
            operands.extend(words[index + 1 :])
            break
        if word.startswith("--") and len(word) > 2:
            name = word.split("=", 1)[0]
            if "=" not in word and name in value_long:
                index += 1
        elif word.startswith("-") and len(word) > 1:
            cluster = word[1:]
            for position, letter in enumerate(cluster):
                if letter in value_letters:
                    if position == len(cluster) - 1:
                        index += 1
                    break
        else:
            operands.append(word)
        index += 1
    return operands


def _write_option_guard(
    words: list[str],
    segment: str,
    *,
    value_letters: frozenset[str],
    write_letters: frozenset[str],
    write_long: frozenset[str],
    description: str,
) -> Verdict | None:
    """只读命令里发现写选项时升级为 L2；没有命中返回 None。"""
    hit = _scan_write_option(
        words,
        value_letters=value_letters,
        write_letters=write_letters,
        write_long=write_long,
    )
    if not hit:
        return None
    return Verdict(
        CommandLevel.MUTATE,
        f"{description}（{hit}）会写入文件，需要人工确认",
        segment,
    )


def _guard_sort(words: list[str], segment: str) -> Verdict | None:
    """`sort -o/--output` 会写文件，不能按只读放行。"""
    return _write_option_guard(
        words,
        segment,
        value_letters=frozenset("kStT"),
        write_letters=frozenset("o"),
        write_long=frozenset({"--output"}),
        description="sort 的输出选项",
    )


def _guard_tree(words: list[str], segment: str) -> Verdict | None:
    """`tree -o/--output` 会写文件，不能按只读放行。"""
    return _write_option_guard(
        words,
        segment,
        value_letters=frozenset("LPI"),
        write_letters=frozenset("o"),
        write_long=frozenset({"--output"}),
        description="tree 的输出选项",
    )


def _guard_yq(words: list[str], segment: str) -> Verdict | None:
    """`yq -i/--inplace` 会原地改文件。"""
    return _write_option_guard(
        words,
        segment,
        value_letters=frozenset("o"),
        write_letters=frozenset("i"),
        write_long=frozenset({"--inplace", "--in-place"}),
        description="yq 的原地写入选项",
    )


def _guard_date(words: list[str], segment: str) -> Verdict | None:
    """`date -s/--set` 会修改系统时间。"""
    return _write_option_guard(
        words,
        segment,
        value_letters=frozenset("dfrI"),
        write_letters=frozenset("s"),
        write_long=frozenset({"--set"}),
        description="date 的设置选项",
    )


def _guard_uniq(words: list[str], segment: str) -> Verdict | None:
    """`uniq IN OUT` 的第二个路径参数是输出文件。"""
    operands = _positional_operands(
        words,
        value_letters=frozenset("fsw"),
        value_long=frozenset(
            {"--skip-fields", "--skip-chars", "--check-chars"}
        ),
    )
    if len(operands) >= 2 and operands[1] != "-":
        return Verdict(
            CommandLevel.MUTATE,
            "uniq 的第二个路径参数会写入文件，需要人工确认",
            segment,
        )
    return None


def _guard_xxd(words: list[str], segment: str) -> Verdict | None:
    """`xxd IN OUT` 的第二个路径参数是输出文件。"""
    operands = _positional_operands(
        words, value_letters=frozenset("clsgon")
    )
    if len(operands) >= 2 and operands[1] != "-":
        return Verdict(
            CommandLevel.MUTATE,
            "xxd 的第二个路径参数会写入文件，需要人工确认",
            segment,
        )
    return None


def _guard_file(words: list[str], segment: str) -> Verdict | None:
    """`file -C/--compile` 会写编译后的 magic 文件。"""
    return _write_option_guard(
        words,
        segment,
        value_letters=frozenset(),
        write_letters=frozenset("C"),
        write_long=frozenset({"--compile"}),
        description="file 的编译选项",
    )


_READ_SIDE_EFFECT_GUARDS = {
    "sort": _guard_sort,
    "tree": _guard_tree,
    "yq": _guard_yq,
    "date": _guard_date,
    "uniq": _guard_uniq,
    "xxd": _guard_xxd,
    "file": _guard_file,
}


def _classify_segment(segment: str, _depth: int = 0) -> Verdict:
    """给单个命令片段定级。

    先处理能包装/递归执行别名的命令（`command`/`rm`/`export`/`git`），
    再查敏感输出、系统指纹、只读白名单、低风险写与已知变更命令；
    其余一律 L3。`_depth` 限制 `command` 自嵌套，防止分类器递归耗尽。
    """
    words = _tokens(segment)
    if not words:
        return Verdict(CommandLevel.MUTATE, "无法解析的命令片段", segment)

    name = posixpath.basename(words[0])
    handler = _SPECIAL_CLASSIFIERS.get(name)
    if handler is not None:
        return handler(words, segment, _depth)

    # 环境输出即使已经 `env -i` 也按危险处理：CI 注入的凭据、后续新增的
    # 环境变量都不该由模型自行 dump。L3 永远要求人工确认。
    if name in SENSITIVE_OUTPUT_COMMANDS:
        return Verdict(
            CommandLevel.DANGER,
            f"{name} 可能输出进程环境变量（含凭据）",
            segment,
        )

    # 只读但会泄露本机系统/网络指纹：不能因为“没有副作用”就静默放行。
    # 用 L3 而不是 L2，确保 `approval_mode=approve` 也不能自动执行。
    if name in SENSITIVE_INFO_COMMANDS:
        return Verdict(
            CommandLevel.DANGER,
            f"{name} 会读取本机系统/网络信息（主机名、IP、内核、用户或资源布局）",
            segment,
        )

    if name in READ_ONLY_COMMANDS:
        guard = _READ_SIDE_EFFECT_GUARDS.get(name)
        if guard is not None:
            verdict = guard(words, segment)
            if verdict is not None:
                return verdict
        return Verdict(CommandLevel.READ, f"{name} 属于只读命令", segment)
    if name in LOW_WRITE_COMMANDS:
        return _classify_low_write(name, words, segment)
    if name in MUTATE_COMMANDS:
        return Verdict(
            CommandLevel.MUTATE,
            f"{name} 是已知的构建/依赖/测试命令",
            segment,
        )

    # 未登记命令一律 L3：`approve` 只自动放行已识别的 L2，不能再把
    # “未知脚本/包装器”当成可直接执行的变更操作。
    return Verdict(
        CommandLevel.DANGER,
        f"未登记的命令（{name}）无法安全分级",
        segment,
    )


def _classify_low_write(
    name: str, words: list[str], segment: str
) -> Verdict:
    """低风险写命令的细化：无 `-i` 的 sed 只是读，不能置 dirty。"""
    if name != "sed":
        return Verdict(CommandLevel.LOW_WRITE, f"{name} 属于低风险写命令", segment)
    # 组合短选项也必须识别：`sed -ri` / `-ni` / `-Ei` / `-i.bak` 都会原地写。
    # `-e/-f/-l` 带值，它们后面的内容可能是脚本或文件名（如 `-e '-i'`），
    # 不能被当成选项。
    hit = _scan_write_option(
        words,
        value_letters=frozenset("efl"),
        write_letters=frozenset("i"),
        write_long=frozenset({"--in-place"}),
    )
    if hit:
        return Verdict(
            CommandLevel.MUTATE,
            f"sed 的 {hit} 会原地改写文件",
            segment,
        )
    # 不带 -i 的 sed 只写 stdout；输出重定向已在 classify() 单独拦截。
    # 早先一律按 LOW_WRITE 处理，导致 `sed -n '1,5p' file` 这种纯读
    # 也会置 dirty，探索步被误拉去跑全量测试。
    return Verdict(CommandLevel.READ, "sed 不带 -i 时只读", segment)


def _classify_export(
    words: list[str], segment: str, _depth: int = 0
) -> Verdict:
    """`export` 一般按 L2；改 PATH/LD_PRELOAD 等解析相关变量升 L3。"""
    if _has_unsafe_env_assignment(words[1:]):
        return Verdict(
            CommandLevel.DANGER,
            "export 修改了会影响命令解析的环境变量",
            segment,
        )
    return Verdict(CommandLevel.MUTATE, "export 会修改会话环境", segment)


def _classify_command_builtin(
    words: list[str], segment: str, depth: int
) -> Verdict:
    """`command` 只允许 `-v/-V` 查询；其余形式递归判定真实命令。"""
    if depth >= 8:
        return Verdict(
            CommandLevel.DANGER, "command 嵌套过深，无法安全分级", segment
        )
    rest = words[1:]
    if not rest:
        return Verdict(CommandLevel.MUTATE, "command 没有可执行参数", segment)
    if rest[0] in {"-v", "-V"}:
        return Verdict(
            CommandLevel.READ, "command -v/-V 只查询命令位置", segment
        )
    idx = 0
    while idx < len(rest) and rest[idx] == "-p":
        idx += 1
    if idx >= len(rest):
        return Verdict(CommandLevel.MUTATE, "command 缺少可执行参数", segment)
    if rest[idx].startswith("-"):
        return Verdict(
            CommandLevel.MUTATE,
            f"command 选项无法安全分级：{rest[idx]}",
            segment,
        )
    return _classify_segment(shlex.join(rest[idx:]), depth + 1)


def _classify_rm(
    words: list[str], segment: str, _depth: int = 0
) -> Verdict:
    """按语义识别递归/强制删除，避免 `-r -f` 拆开写绕过 `-rf` 规则。"""
    recursive = False
    force = False
    for word in words[1:]:
        if word == "--":
            break
        if word in {"-r", "-R", "--recursive"}:
            recursive = True
        elif word in {"-f", "--force"}:
            force = True
        elif word == "--no-preserve-root":
            return Verdict(
                CommandLevel.DANGER, "rm 使用 --no-preserve-root", segment
            )
        elif word.startswith("--"):
            continue
        elif word.startswith("-") and len(word) > 1:
            flags = word[1:]
            recursive = recursive or ("r" in flags or "R" in flags)
            force = force or ("f" in flags)
    if recursive:
        return Verdict(
            CommandLevel.DANGER, "递归删除目录树会丢失未备份内容", segment
        )
    if force:
        return Verdict(CommandLevel.MUTATE, "强制删除文件", segment)
    return Verdict(CommandLevel.MUTATE, "rm 会删除文件", segment)


def _has_unsafe_env_assignment(items: list[str]) -> bool:
    """是否出现可劫持命令解析/加载的环境变量赋值（PATH/LD_PRELOAD 等）。"""
    for item in items:
        name, sep, _value = item.partition("=")
        if sep and name in _UNSAFE_ENV_VARS:
            return True
    return False


def _leading_env_assignments(segment: str) -> list[str]:
    """解析命令前缀的 `VAR=value`（只看真正位于 argv 起点的赋值）。"""
    match = re.match(
        r"^\s*((?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)+)", segment
    )
    if match is None:
        return []
    return match.group(1).split()


def _git_subcommand(
    words: list[str],
) -> tuple[int, Verdict | None]:
    """剥离 git 全局选项；返回子命令下标或一条拒绝判定。"""
    idx = 1
    while idx < len(words):
        word = words[idx]
        if word in _GIT_GLOBAL_OPTS_WITH_VALUE:
            idx += 2
            continue
        if word in {"-c", "--config-env"}:
            return idx, Verdict(
                CommandLevel.DANGER,
                "git -c/--config-env 可注入会执行命令的配置",
            )
        if word.startswith(("--git-dir=", "--work-tree=", "--namespace=")):
            idx += 1
            continue
        if word.startswith("--exec-path"):
            return idx, Verdict(
                CommandLevel.DANGER,
                "git --exec-path 可改变子命令查找路径",
            )
        if word in _GIT_GLOBAL_OPTS:
            idx += 1
            continue
        if word.startswith("-"):
            return idx, Verdict(
                CommandLevel.MUTATE,
                f"未识别的 git 全局选项：{word}",
            )
        break
    return idx, None


def _classify_git_push(segment: str, args: list[str]) -> Verdict:
    """`git push` 已知会改远端；任何强制形式升 L3。"""
    force = any(
        a.startswith("+")
        or a in {"--force", "-f", "--force-with-lease", "--force-if-includes"}
        for a in args
    )
    if force:
        return Verdict(
            CommandLevel.DANGER, "强制推送会覆盖远端历史", segment
        )
    return Verdict(CommandLevel.MUTATE, "git push 会改变远端仓库", segment)


def _classify_git_config(segment: str, args: list[str]) -> Verdict:
    """`git config` 按参数区分只读查询、仓库写与全局/系统写。

    全局/系统配置能注入 fsmonitor/pager/credential 等命令执行，按 L3。
    """
    if not args or any(a in _READ_GIT_CONFIG_FLAGS for a in args):
        return Verdict(CommandLevel.READ, "git config 只读查询", segment)
    if any(a in {"--global", "--system"} for a in args):
        return Verdict(
            CommandLevel.DANGER,
            "git 全局/系统配置可注入 fsmonitor/pager/credential 等命令",
            segment,
        )
    return Verdict(CommandLevel.MUTATE, "git config 会修改仓库配置", segment)


def _classify_git_remote(segment: str, args: list[str]) -> Verdict:
    """`git remote` 的查询形式只读，其余会改远端配置。"""
    if not args or args[0] in {"-v", "--verbose", "show", "get-url"}:
        return Verdict(CommandLevel.READ, "git remote 只读查询", segment)
    return Verdict(CommandLevel.MUTATE, "git remote 会修改远端配置", segment)


def _classify_git_branch(segment: str, args: list[str]) -> Verdict:
    """`git branch` 查询只读；删除分支升 L3，其余变更 L2。"""
    if not args or all(a in _READ_GIT_BRANCH_FLAGS for a in args):
        return Verdict(CommandLevel.READ, "git branch 只读查询", segment)
    if any(a in {"-D", "--delete"} for a in args):
        return Verdict(
            CommandLevel.DANGER, "git branch --delete 删除分支", segment
        )
    return Verdict(CommandLevel.MUTATE, "git branch 会修改分支", segment)


def _classify_git_tag(segment: str, args: list[str]) -> Verdict:
    """`git tag` 查询只读；删除标签升 L3，其余变更 L2。"""
    if not args or all(a in _READ_GIT_TAG_FLAGS for a in args):
        return Verdict(CommandLevel.READ, "git tag 只读查询", segment)
    if any(a in {"-d", "--delete"} for a in args):
        return Verdict(
            CommandLevel.DANGER, "git tag --delete 删除标签", segment
        )
    return Verdict(CommandLevel.MUTATE, "git tag 会创建或修改标签", segment)


def _classify_git_stash(segment: str, args: list[str]) -> Verdict:
    """`git stash` 查询只读；drop/clear 会丢改动，升 L3。"""
    if not args or args[0] in {"list", "show", "-l", "--list"}:
        return Verdict(CommandLevel.READ, "git stash 只读查询", segment)
    if args[0] in {"drop", "clear"}:
        return Verdict(
            CommandLevel.DANGER, "git stash drop/clear 会丢弃改动", segment
        )
    return Verdict(
        CommandLevel.MUTATE, "git stash 会修改工作区状态", segment
    )


def _classify_git_generic(segment: str, sub: str) -> Verdict:
    """未单独处理的 git 子命令：危险 > 只读 > 低风险写 > 其余 L2。"""
    if sub in GIT_DANGER_SUBCOMMANDS:
        return Verdict(CommandLevel.DANGER, f"git {sub} 具有破坏性", segment)
    if sub in GIT_READ_SUBCOMMANDS:
        return Verdict(CommandLevel.READ, f"git {sub} 只读", segment)
    if sub in GIT_LOW_WRITE_SUBCOMMANDS:
        return Verdict(CommandLevel.LOW_WRITE, f"git {sub} 低风险写", segment)
    if sub:
        return Verdict(
            CommandLevel.MUTATE, f"git {sub} 可能改变仓库状态", segment
        )
    return Verdict(CommandLevel.READ, "git 无子命令", segment)


def _classify_git(
    words: list[str], segment: str, _depth: int = 0
) -> Verdict:
    """git 全局选项先剥离，再按子命令及其参数分级。

    `config/remote/branch/tag/stash` 都有读写两种形态，不能按子命令名
    一概放行；`-c/--config-env` 与 `--exec-path` 还能注入命令执行，按 L3。
    """
    idx, refusal = _git_subcommand(words)
    if refusal is not None:
        return Verdict(refusal.level, refusal.reason, segment)
    sub = words[idx] if idx < len(words) else ""
    args = words[idx + 1 :] if idx + 1 < len(words) else []
    handler = _GIT_SUBCOMMAND_CLASSIFIERS.get(sub)
    if handler is not None:
        return handler(segment, args)
    return _classify_git_generic(segment, sub)


_SPECIAL_CLASSIFIERS = {
    "command": _classify_command_builtin,
    "rm": _classify_rm,
    "export": _classify_export,
    "git": _classify_git,
}

_GIT_SUBCOMMAND_CLASSIFIERS = {
    "push": _classify_git_push,
    "config": _classify_git_config,
    "remote": _classify_git_remote,
    "branch": _classify_git_branch,
    "tag": _classify_git_tag,
    "stash": _classify_git_stash,
}


# --------------------------------------------------------------------------
# 引号感知：危险模式与重定向检查只看「会被执行」的部分
#
# 原始全文匹配会把引号里的普通字符串当成命令 —— `grep -rn "rm -rf" docs/`
# 只是在搜索，却会被判 L3。这里把引号内的字面量屏蔽掉，但保留真正会执行的
# 命令替换（$()/反引号）：`echo "$(rm -rf /)"` 里的内容照样会被执行。
# --------------------------------------------------------------------------

# 把字符串当命令执行的包装（`sh -c "..."`）：其引号内容必须照常扫描
_SHELL_WRAPPER_RE = re.compile(r"\b(?:ba|z|da|k)?sh\b[^\n]*\s-[A-Za-z]*c\b")


def _match_paren(text: str, open_idx: int) -> int:
    """返回与 text[open_idx]（`(`）配对的 `)` 下标；找不到则返回末尾。"""
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n - 1


def _keep_executables(inner: str) -> str:
    """双引号内只有 $()/反引号会被执行：保留它们，其余字面量换成空格。"""
    out: list[str] = []
    i, n = 0, len(inner)
    while i < n:
        if inner.startswith("$(", i):
            end = _match_paren(inner, i + 1)
            out.append(inner[i : end + 1])
            i = end + 1
        elif inner[i] == "`":
            j = inner.find("`", i + 1)
            j = n if j == -1 else j + 1
            out.append(inner[i:j])
            i = j
        elif inner[i] == "\\" and i + 1 < n:
            i += 2
        else:
            out.append(" ")
            i += 1
    return "".join(out)


def _mask_quoted(command: str) -> str:
    """屏蔽引号内的字面量，保留命令替换内容。

    单引号内一切皆字面量，整段屏蔽；双引号内只有 $()/反引号会执行，保留之。
    屏蔽后长度与下标仍大致对齐，便于复用既有的正则。
    """
    out: list[str] = []
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and i + 1 < n:
            out.append(command[i + 1])
            i += 2
        elif ch == "'":
            j = command.find("'", i + 1)
            j = n if j == -1 else j
            out.append(" " * (j - i + 1))
            i = j + 1
        elif ch == '"':
            j = i + 1
            while j < n and command[j] != '"':
                j += 2 if command[j] == "\\" else 1
            out.append('"' + _keep_executables(command[i + 1 : j]) + '"')
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


# --------------------------------------------------------------------------
# 自动放行命令的越界/隐藏命令升级
#
# 只读白名单管的是「命令名」，管不了「参数」：cat/find/grep 都是只读命令，
# 却能读到工作区外。这里是词法级的 best-effort 兜底 —— 不做硬拦截，
# 而是升级到 L2 交人工确认，既挡住静默越权，又不误杀合法的一次性读取。
# --------------------------------------------------------------------------

_FIND_COMMANDS = frozenset({"find", "fd"})
# 这些动作会在工作区里外执行/删除文件，只读命令名兜不住
_FIND_EXEC_FLAGS = frozenset(
    {
        "-exec",
        "-execdir",
        "-ok",
        "-okdir",
        "-delete",
        "-fprint",
        "-fprint0",
        "-fprintf",
        "-fls",
    }
)
# 设备/伪文件不是文件系统数据，读写无副作用
_SAFE_EXTERNAL_PATHS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"})

# agent 自己的工作目录（备份/审计）。shell 不该碰它，git 也不该把它纳入版本控制。
# 与 snapshots.AGENT_STATE_DIRNAME 一致；这里不跨模块 import，避免 policy 依赖存储层。
_AGENT_STATE_DIR = ".agent"
# `git add` 的整树暂存：会隐式把 .agent/ 一起加进索引
_GIT_ADD_ALL = frozenset({"-A", "--all", "-a", "."})

# 变量与命令替换：可能藏起真正的路径或命令（`cat $HOME/.ssh/id_rsa`）。
# 进程替换 `<(...)` / `>(...)` 同样会执行子命令，必须一起拦截 ——
# `cat <(uname -a)` 否则会被当成一条普通的只读 `cat` 放行。
_HIDDEN_EXPANSION_RE = re.compile(r"\$[A-Za-z_{(]|`|[<>]\(")


def _is_external_path_token(word: str) -> bool:
    """看起来像「工作区外的路径」。

    相对路径按 cwd（= 工作区）解析，天然在界内，不在此列；只认绝对路径、
    家目录 `~`（含 `~user`）与向上一级穿越 `..`。工作区内的绝对路径也会被算进来 ——
    这是有意的保守：让模型用相对路径或文件工具，代价只是一次确认。

    `~user` 必须一起认：shell 会把 `~root` 展开成那个用户的家目录，只判裸 `~`
    与 `~/` 会让 `cat ~root/.ssh/id_rsa` 整个漏过去。
    """
    if not word or word in _SAFE_EXTERNAL_PATHS:
        return False
    return (
        word.startswith("/")
        or word.startswith("~")
        or word == ".."
        or word.startswith("../")
        or "/../" in word
        or word.endswith("/..")
    )


def _ansi_quoted_path(word: str) -> str | None:
    """认出 `$'...'` / `$"..."` 里藏的工作区外路径。

    这两种引用会被 shell **展开**（ANSI-C 转义 / 本地化），内容不是字面量：
    `cat $'/etc/passwd'` 读的确实是工作区外。但 shlex 去掉引号后只剩
    `$/etc/passwd`，`startswith("/")` 判定整个漏掉，于是它被判成 L0 自动放行。

    不能反过来一刀切「出现 `$'` 就升级」—— 那样连 `echo $'rm -rf /'` 这种
    完全惰性的字面量也要人工确认。所以按展开后的值判定：只有像越界路径的才升级。
    转义序列（`$'\\x2fetc'`）无法便宜地还原，一律按隐藏处理。
    """
    if not word.startswith("$") or len(word) < 2:
        return None
    body = word[1:]
    if "\\" in body:
        return word
    return word if _is_external_path_token(body) else None


def _escalate_auto_command(
    command: str, read_deny_globs: str = ""
) -> Verdict | None:
    """对会直接放行的命令做越界检查；命中返回升级后的 Verdict，否则 None。

    分两档，别混用：

    - **`DANGER`（L3）**：会把**工作区外或秘密文件的内容读进上下文**的
      （越界路径、`.env`/私钥、变量/命令替换藏起来的路径）。这些必须走 L3，
      因为 L2 在 `approval_mode=approve` 下会被自动放行 —— 用 L2 等于让
      `cat .env`、`cat ~/.ssh/id_rsa` 无人确认就执行。L3 是唯一不会被
      「自动批准」与 `AGENT_ALLOW_RULES` 覆盖的等级。
    - **`MUTATE`（L2）**：会改动工作区/索引但**不涉及外泄**的
      （`git add -A`、`.agent/` 引用）。
    - `find -exec/-delete` 与 `PATH=/tmp` 这类前缀一律按 L3：前者能执行任意
      命令，后者能劫持后续命令解析，都已越过“只影响工作区”的边界。
    """
    if _HIDDEN_EXPANSION_RE.search(command):
        return Verdict(
            CommandLevel.DANGER,
            "命令含变量或命令替换，可能隐藏工作区外的访问，需要人工确认",
        )
    for segment in split_segments(command):
        if _has_unsafe_env_assignment(_leading_env_assignments(segment)):
            return Verdict(
                CommandLevel.DANGER,
                "命令前缀修改了影响命令解析的环境变量（PATH/LD_PRELOAD 等）",
                segment,
            )
        words = _tokens(segment)
        if not words:
            continue
        name = posixpath.basename(words[0])
        if name in _FIND_COMMANDS and any(w in _FIND_EXEC_FLAGS for w in words[1:]):
            return Verdict(
                CommandLevel.DANGER,
                f"{name} 的 -exec/-delete 会执行任意命令或删除文件，需要人工确认",
                segment,
            )
        # `rg --pre` 会在检索前执行任意命令；`sort --compress-program`
        # 同理。只读命令名兜不住这种“参数即执行”的形态。
        if name == "rg" and any(
            w == "--pre" or w.startswith("--pre=") for w in words[1:]
        ):
            return Verdict(
                CommandLevel.DANGER,
                "rg --pre 会执行任意命令，需要人工确认",
                segment,
            )
        if name == "sort" and any(
            w == "--compress-program"
            or w.startswith("--compress-program=")
            for w in words[1:]
        ):
            return Verdict(
                CommandLevel.DANGER,
                "sort --compress-program 会执行任意命令，需要人工确认",
                segment,
            )
        # `git add -A` / `git add .` 会隐式把 .agent/ 纳入索引 ——
        # git_add 工具有过滤，但经 shell 走的是同一条 git，必须在这里补上
        if name == "git" and words[1:2] == ["add"] and any(w in _GIT_ADD_ALL for w in words[2:]):
            return Verdict(
                CommandLevel.MUTATE,
                f"git add 整树暂存可能把 {_AGENT_STATE_DIR}/ 纳入，需要人工确认",
                segment,
            )
        # 递归检索的秘密词最容易把 .env / 凭据文件内容整段带进上下文。
        # 专用 search_code 会过滤秘密文件；这里引导模型改用它。
        if name in {"grep", "rg", "ag", "ack"} and _SECRET_SEARCH_RE.search(
            segment
        ):
            return Verdict(
                CommandLevel.DANGER,
                "检索式疑似指向凭据/密码，可能命中秘密文件；"
                "请改用会过滤秘密文件的 search_code（需要确认才能继续）",
                segment,
            )
        for word in words[1:]:
            # 选项值也可能带路径，例如 --file=/etc/shadow
            candidate = word.split("=", 1)[1] if word.startswith("-") and "=" in word else word
            hidden = _ansi_quoted_path(candidate)
            if hidden is not None:
                return Verdict(
                    CommandLevel.DANGER,
                    f"只读命令的参数经 ANSI-C/本地化引号展开为工作区外路径："
                    f"{hidden}（需要确认）",
                    segment,
                )
            if candidate == _AGENT_STATE_DIR or candidate.startswith(_AGENT_STATE_DIR + "/"):
                return Verdict(
                    CommandLevel.MUTATE,
                    f"引用了 agent 内部目录 {_AGENT_STATE_DIR}/（备份与审计），需要人工确认",
                    segment,
                )
            if is_protected_read_path(candidate, read_deny_globs):
                return Verdict(
                    CommandLevel.DANGER,
                    f"只读命令引用了受保护的秘密文件：{candidate}（需要确认）",
                    segment,
                )
            # `cat .env*` / `cat *.key` 在 shell 展开前不会精确命中某个 glob，
            # 但前缀/扩展名已经暴露了意图，按保守方向升级。
            if might_reference_secret(candidate):
                return Verdict(
                    CommandLevel.DANGER,
                    f"只读命令的参数疑似指向秘密文件：{candidate}（需要确认）",
                    segment,
                )
            if _is_external_path_token(candidate):
                return Verdict(
                    CommandLevel.DANGER,
                    f"只读命令引用了工作区外的路径：{candidate}（需要确认）",
                    segment,
                )
    return None


def classify(
    command: str,
    *,
    read_deny_globs: str = "",
    lab_network: Any | None = None,
) -> Verdict:
    """对整条命令给出风险判定，取所有片段中的最高级别。

    `read_deny_globs` 是会话配置追加的秘密文件 glob；只影响参数升级判断，
    不影响命令名分级。`lab_network` 只对显式 lab 档生效，且危险模式仍先拦。
    """
    if not command or not command.strip():
        return Verdict(CommandLevel.READ, "空命令")

    # 危险模式只看会被执行的部分：引号里的普通字符串不算命令。
    # 但 `sh -c "..."` 会把引号内容当命令执行，这时退回原始全文扫描。
    masked = _mask_quoted(command)
    danger_target = command if _SHELL_WRAPPER_RE.search(masked) else masked
    for pattern, desc in _DANGER_RE:
        if pattern.search(danger_target):
            return Verdict(CommandLevel.DANGER, f"命中危险模式：{desc}")

    stripped = _NOOP_REDIRECT_RE.sub("", masked)
    if re.search(r">", stripped):
        return Verdict(CommandLevel.MUTATE, "输出重定向会写入文件，请改用文件工具")

    worst = Verdict(CommandLevel.READ, "无副作用")
    for segment in split_segments(command):
        lab = (
            lab_network.classify_segment(segment)
            if lab_network is not None
            else None
        )
        verdict = (
            Verdict(CommandLevel(lab[0]), lab[1], segment)
            if lab is not None
            else _classify_segment(segment)
        )
        if verdict.level > worst.level:
            worst = verdict
        if worst.level == CommandLevel.DANGER:
            return worst

    # 本来会直接放行的命令，再看参数是否越界（命令名只读 ≠ 参数安全）
    escalated = _escalate_auto_command(command, read_deny_globs)
    if escalated is not None and escalated.level > worst.level:
        return escalated
    return worst




