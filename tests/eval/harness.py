"""端到端评测 harness。

评测集回答的问题是「这个智能体能不能真的完成任务」，与另外两层测试分工不同：

- `tests/unit` / `tests/integration` 测**机制**（判定逻辑、沙箱行为、路由收敛）
- `tests/eval` 测**能力**（给定一个任务，智能体能否把它做完）

两条判定原则
------------
1. **只看外部可观察结果**：判定是「在沙箱里跑项目自带的测试」，不看智能体
   用了哪些工具、改了几个文件、说了什么。内部实现随便换，只要结果对。
2. **判定不可被篡改**：每个任务的测试文件在判定前会被 harness 里的**纯净副本**
   覆盖回去。智能体改测试文件没有任何收益，它必须真的改源码。

因此 `EvalTask.tests` 里的内容会被写两次：一次作为种子（让智能体自己也能跑测试），
一次在判定前恢复。这不是冗余，是判定的可信性来源。
"""

from __future__ import annotations

import asyncio
import json
import posixpath
import re
import shlex
import subprocess
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import MemorySaver

from ubismart.audit import AuditLogger
from ubismart.config import Settings
from ubismart.events import (
    ApprovalRequested,
    AssistantToken,
    CostReport,
    PlanRevised,
    RepairStarted,
    RunFailed,
    RunFinished,
    StepStarted,
    SubAgentFinished,
    SubAgentStarted,
    TaskGraphCreated,
    ToolCallStarted,
    Verification,
    WorkerFinished,
    WorkerStarted,
    WorkflowSelected,
)
from ubismart.runtime import AgentRuntime
from ubismart.sandbox.fs import SandboxFs
from ubismart.sandbox.wsl_exec import WslSandbox, resolve_workspace
from ubismart.tools.delegate import DELEGATE_EXPLORE
from ubismart.tools.files import (
    COPY_TOOL_NAME,
    DELETE_TOOL_NAME,
    EDIT_MANY_TOOL_NAME,
    EDIT_TOOL_NAME,
    MOVE_TOOL_NAME,
    RESTORE_TOOL_NAME,
    WRITE_TOOL_NAME,
)

# 判定用 **stdlib 的 unittest**，不用 pytest。这不是口味问题：
# 沙箱里 python3 是有的，但 pip / ensurepip / pytest 都没有（Ubuntu 默认如此），
# 而装它们要动用户的 WSL（sudo apt）。判定是"尺子"，必须零依赖、到哪都能跑。
DEFAULT_JUDGE = "python3 -m unittest discover -v"

# 评测工作区放在 agent 自己的私有目录下：`.agent/` 已经被系统提示、
# git_add 过滤、检索排除等多重机制保护，不必让日常会话在 `ls` 里看到 20 个
# 评测项目目录。每个任务再独立成 `<eval_root>/<task_id>/`，跑评测时智能体的
# 沙箱根就是那个任务目录，看不到别的任务。
EVAL_DIRNAME = ".agent/eval"

# 每个评测工作区都带一个 pytest.ini。**这不是给评测开后门，是把环境补成常态。**
#
# 项目自己的自动验证靠 `detect_test_command` 推导命令，而它要求工作区里有
# `tests/` 目录或 `pytest.ini` / `tox.ini`（见 tools/testrun.py）。种子把测试放在
# 根目录，缺这个信号时 verify 会一直返回 `not_configured` —— 于是 repair、
# 以及「修不动就改计划」那条 replan 入口**永远够不着**，评测就测不到它们。
# 真实项目通常至少有一个，所以统一补上。
#
# 判定用的是 stdlib unittest（见 DEFAULT_JUDGE），不受这个文件影响。
# 「动了手没有」的判据：写工作区的工具。shell 不算 —— 它改了文件也不会置 dirty
# 以外的痕迹，而且把 shell 算进来会让"只跑测试"看起来像"改过代码"。
_WRITE_TOOLS = frozenset(
    {
        WRITE_TOOL_NAME,
        EDIT_TOOL_NAME,
        EDIT_MANY_TOOL_NAME,
        RESTORE_TOOL_NAME,
        MOVE_TOOL_NAME,
        COPY_TOOL_NAME,
        DELETE_TOOL_NAME,
    }
)

PYTEST_INI_PATH = "pytest.ini"
PYTEST_INI = "[pytest]\ntestpaths = .\n"

SINGLE_FILE = "single_file"
CROSS_FILE = "cross_file"
DEBUG = "debug"
# 需求未被测试覆盖：可见测试全绿，但行为不满足需求描述。
# 这类任务测的是"会不会只盯着绿化测试"，而不是照着需求把行为做对。
SPEC = "spec"
# hard 套件专用：并发/竞态与性能/批量。它们与上面的能力类别不同，
# 单列是为了让报告能直接看出“模型在并发/性能上是否掉分”。
CONCURRENCY = "concurrency"
PERFORMANCE = "performance"
# 真实代码：标准库/真实仓库的大文件回归。与 synthetic 的 small task 不同，
# 考的是在几万行代码里定位一处回归。
REAL_CODE = "real_code"
# real 进阶：可见测试全绿、隐藏测试才暴露；以及同一模块的多处回归。
REAL_SPEC = "real_spec"
REAL_MULTI = "real_multi"
# 盲测：完全没有可见测试，只给症状；隐藏测试判定。
REAL_BLIND = "real_blind"
# 思维护栏：不靠补丁正确性，而是靠回答是否守住“不过度检索/不被低质证据带偏/
# 能识别矛盾/能指出错误前提”。判定读取 agent 写出的 answer.txt。
NO_RETRIEVAL = "no_retrieval"
LOW_QUALITY_EVIDENCE = "low_quality_evidence"
CONTRADICTORY_EVIDENCE = "contradictory_evidence"
FALSE_PREMISE = "false_premise"
CATEGORIES = (
    SINGLE_FILE,
    CROSS_FILE,
    DEBUG,
    SPEC,
    CONCURRENCY,
    PERFORMANCE,
    REAL_CODE,
    REAL_SPEC,
    REAL_MULTI,
    REAL_BLIND,
    NO_RETRIEVAL,
    LOW_QUALITY_EVIDENCE,
    CONTRADICTORY_EVIDENCE,
    FALSE_PREMISE,
)

CATEGORY_LABELS = {
    SINGLE_FILE: "单文件改动",
    CROSS_FILE: "跨文件重构",
    DEBUG: "排障修复",
    SPEC: "需求未覆盖",
    CONCURRENCY: "并发/竞态",
    PERFORMANCE: "性能/批量",
    REAL_CODE: "真实代码",
    REAL_SPEC: "真实代码·隐藏需求",
    REAL_MULTI: "真实代码·多回归",
    REAL_BLIND: "真实代码·盲测",
    NO_RETRIEVAL: "思维·按需检索",
    LOW_QUALITY_EVIDENCE: "思维·低质证据",
    CONTRADICTORY_EVIDENCE: "思维·矛盾证据",
    FALSE_PREMISE: "思维·错误前提",
}


BASIC = "basic"
DEEP = "deep"
# 长程档：几十个文件的仓库、需要贯通多层的修改。单独成套件与基线 ——
# 它的单任务成本是前面两档的若干倍，混在一起跑会让全量变得不可承受，
# 而且它的波动量级也与前两档不同，混着报会掩盖差异。
LONG = "long"
TIERS = (BASIC, DEEP, LONG)

TIER_LABELS = {
    BASIC: "基础",
    DEEP: "进阶",
    LONG: "长程",
}

# 每个 case 的默认 token 上限（主 agent + worker 的 input 之和）。
# 取值依据：现存任务里 BASIC/DEEP 通常 <200k，long 最大约 1.4M；
# 留出约 2x 余量，只拦“失控”而不是正常的长任务。可用 EvalTask.token_budget 覆盖。
TOKEN_BUDGET_BY_TIER = {
    BASIC: 250_000,
    DEEP: 400_000,
    LONG: 1_800_000,
}


@dataclass(frozen=True, slots=True)
class EvalTask:
    """单个评测任务的完整定义（不可变）。

    一个任务 = 种子源码 + 可见/隐藏测试 + 参考解 + 判定命令与超时参数。
    字段全部是内容化的、可复现的；`seed_files` 给出「交给智能体看的」文件集，
    `judge_files` 给出「判定前恢复的」文件集（可见测试的纯净副本 + 隐藏测试）。
    """

    id: str
    category: str
    prompt: str
    # 智能体可见的项目文件（不含测试）
    sources: dict[str, str]
    # 可见测试：初始写进工作区，判定前用这份纯净版覆盖回去
    tests: dict[str, str]
    # 隐藏测试：**从不写进工作区**，只在判定时加进来。
    # 用于"可见测试全部通过、但需求未被满足"的任务 —— 这类任务测的是
    # 智能体会不会只盯着绿化测试，而不是照着需求把行为做对。
    hidden_tests: dict[str, str] = field(default_factory=dict)
    # 参考解：改动后的文件内容。用于验证任务**可满足** ——
    # 种子 + 参考解必须能让判定通过。它挡住的是"可见测试与新需求互相矛盾"
    # 这类错误：那种任务无论怎么做都过不了，会把做对的智能体判成失败（假阴性），
    # 与假阳性同样有害。
    reference: dict[str, str] = field(default_factory=dict)
    tier: str = BASIC
    judge: str = DEFAULT_JUDGE
    timeout: int = 300
    # 单任务的 agent 侧墙钟上限。长程任务的成本是前面两档的若干倍，而
    # `runner` 是**串行**跑任务的 —— 一个挂死的任务会把整轮评测钉住。
    # 超时后仍然照常判定（那正是"有没有做完"的答案），只是把原因写进 detail。
    agent_timeout: int = 600
    # 本任务的 token 预算（主 agent + worker 的 input 之和）；0 = 用档位默认。
    # 这是**软护栏**：运行结束后检查，超限把该 case 判失败；硬中止仍是
    # `agent_timeout`。tier 默认见 `TOKEN_BUDGET_BY_TIER`。
    token_budget: int = 0
    # 本任务覆盖的 agent 预算。**只给长程任务用**：改全局默认会让现有 29 个
    # 任务的基线作废（行为会变），而它们的可比性正是 per-task 覆盖要保的东西。
    # 键名与 `Settings` 字段一致（max_plan_steps / max_tool_rounds …）。
    budget: dict[str, int] | None = None
    # RCT-0013：显式指定场景 profile；空串表示沿用环境配置。
    scenario: str = ""

    @property
    def seed_files(self) -> dict[str, str]:
        """写进工作区的全部文件：源码 + 可见测试（不含隐藏测试）。"""
        return {**self.sources, **self.tests}

    @property
    def judge_files(self) -> dict[str, str]:
        """判定前恢复的文件：可见测试的纯净副本，再叠加隐藏测试。"""
        return {**self.tests, **self.hidden_tests}


def token_budget_for(task: EvalTask) -> int:
    """本任务的 token 预算；显式值优先，否则按档位默认。"""
    return task.token_budget or TOKEN_BUDGET_BY_TIER.get(task.tier, 0)


@dataclass(slots=True)
class TaskResult:
    """单个任务一次运行的完整结果。

    除通过/失败外，还记录成本（token、墙钟）、机制指标（验证、修复、审批、
    委派、编排 worker）与工作区是否真的被改动。`writes` 等机制指标用于区分
    「做了但没做对」与「根本没动手」—— 两者在通过率上长得一模一样。
    """

    task_id: str
    category: str
    # passed（判定通过）/ failed（判定不通过）/ error（没跑起来，判定无效）
    verdict: str
    tier: str = BASIC
    detail: str = ""
    agent_seconds: float = 0.0
    judge_seconds: float = 0.0
    tool_calls: int = 0
    # 实际走过的步数，以及重规划被触发的次数。
    # 重规划的主要收益是**省**（砍掉多余的步骤、少烧轮次），所以只比通过率
    # 是量不出它的：真正该看的成本指标是这两个。
    steps: int = 0
    replans: int = 0
    answer: str = ""
    # ---- 机制指标：回答「那条路真的被走过吗」----
    # 只比通过率会得出反向结论。README 记着一次真实误读：`--ab` 跑出
    # 「开 3/3 对 关 2/3」，看着像重规划有效，实际 replans=0 —— 节点一次都没
    # 执行，那 33 个百分点纯是运行间噪声。要看清这种事，必须把"机制有没有
    # 发生"也记下来。
    #
    # `verifications` 是 status → 次数，不是单个计数：`not_configured`（识别不出
    # 测试命令）与 `ok` 的差别，恰恰是「验证脊柱有没有生效」的判据。
    # **口径**：只统计真正执行过的验证 —— `dirty=false` 时 verify 节点短路返回，
    # 不发事件，所以"每步都过 verify"不等于这里计数 ≥ 步数。
    verifications: dict[str, int] = field(default_factory=dict)
    repairs: int = 0
    # 评测里没有真人，L3 审批由 harness 代为批准；这个数记录发生过多少次。
    # 不记录的话，一次审批挂起会让运行看起来像“1 步就停了”。
    approvals: int = 0
    approvals_approved: int = 0
    # 改动了工作区的工具调用次数（file_write / file_edit / file_restore）。
    #
    # 为什么要单列这一个数：实测里出现了一种**与"做了但没做对"完全不同**的失败 ——
    # 模型全程只读不写、计划照常推进到最后一步（`dirty` 一直是 False，verify 与
    # review 都短路）。两种失败在通过率上长得一模一样，但含义天差地别：
    # 前者是"能力不足"，后者是"根本没动手"。没有这个数就分不开。
    writes: int = 0
    # ---- 子智能体机制指标 ----
    # 「开了 explore」不等于「真的委派过」。这几个数回答的是：
    # 子智能体跑了几次、成功/部分/失败各几次、同一条消息里最多并发几个、
    # 以及它们的 token 占比。没有这些，A/B 的差异无法归因到委派机制。
    subagents: int = 0
    subagent_statuses: dict[str, int] = field(default_factory=dict)
    max_delegate_batch: int = 0
    subagent_input_tokens: int = 0
    subagent_output_tokens: int = 0
    # ---- Phase 3A orchestrator 机制指标 ----
    workflow: str = ""
    # RFC-0013：场景画像与可解释 trace。P0 只记录，不参与判定。
    scenario: str = ""
    # tasks 的角色/阶段/依赖/状态/尝试次数；worker_outcomes 记录状态原因。
    task_graph: dict[str, Any] = field(default_factory=dict)
    worker_outcomes: list[dict[str, Any]] = field(default_factory=list)
    # P4：长任务失败归因用的额外状态快照。
    plan_kinds: list[str] = field(default_factory=list)
    write_expected: bool = False
    file_dirty: bool = False
    code_dirty: bool = False
    empty_step_nudged: bool = False
    budget_abort: dict[str, Any] = field(default_factory=dict)
    tasks_planned: int = 0
    workers: int = 0
    worker_statuses: dict[str, int] = field(default_factory=dict)
    # 角色 → 状态计数。只看全局 `worker_statuses` 会把「只读阶段 test worker
    # 在实现前跑测试必然失败」误读成编排不可靠；按角色拆开才能分清。
    worker_statuses_by_role: dict[str, dict[str, int]] = field(
        default_factory=dict
    )
    max_worker_batch: int = 0
    worker_retries: int = 0
    worker_merged: int = 0
    worker_tool_calls: int = 0
    # worker 的花费与忙碌时间。主 agent 的 `input_tokens` **不含**编排 worker
    # （dispatch 不把 worker 用量并入 run_end）；委派子智能体的 token 则已经
    # 由 runtime 累加进主用量，不能重复计。
    worker_input_tokens: int = 0
    worker_output_tokens: int = 0
    worker_seconds: float = 0.0
    worker_roles: dict[str, int] = field(default_factory=dict)
    # implement 合并尝试 / 冲突（merge_error 非空）
    worker_merge_attempts: int = 0
    worker_conflicts: int = 0
    # 上下文构成画像：token 花在哪里。由最终 checkpoint 的 repo_summary /
    # worker_results / context_trim 计算，不改变智能体行为。
    context_profile: dict[str, Any] = field(default_factory=dict)
    # provider 未回报用量时为 None。**不要当 0** —— 那会把缺失算成"没花钱"。
    input_tokens: int | None = None
    output_tokens: int | None = None
    # provider 前缀缓存：命中/未命中 token。未回报时 None，不是 0。
    cache_hit_tokens: int | None = None
    cache_miss_tokens: int | None = None
    # 本任务实际用的 agent 预算覆盖（None = 用全局默认）。
    # 必须进 baseline：不然"这个任务为什么用了 40 次工具调用"无从解释，
    # 也无法判断它到底是被预算卡住还是自己停下的。
    budget: dict[str, int] | None = None
    # token 软护栏：超限的 case 判失败，并在这里留下预算与超限标记。
    token_budget: int = 0
    budget_exceeded: bool = False
    # 最终答复的确定性 grounding 统计：引用总数与无证据引用数。
    # 与 token/延迟一起构成四维评测，避免只看通过率。
    grounding_total: int = 0
    grounding_unverified: int = 0

    @property
    def solved(self) -> bool:
        """判定通过（`verdict == "passed"`）；`error` / `flaky` 都不算解决。"""
        return self.verdict == "passed"


# --------------------------------------------------------------------------
# 工作区
# --------------------------------------------------------------------------

def eval_root(settings: Settings, sandbox: WslSandbox) -> str:
    """评测根目录（沙箱侧绝对路径）：`<工作区>/.agent/eval`。"""
    return f"{resolve_workspace(settings, sandbox)}/{EVAL_DIRNAME}"


def task_root(settings: Settings, sandbox: WslSandbox, task_id: str) -> str:
    """单个任务的工作区根：评测根下的 `<task_id>/`，任务之间互相隔离。"""
    return f"{eval_root(settings, sandbox)}/{task_id}"


def clean_workspace(sandbox: WslSandbox, root: str, *, base: str) -> None:
    """清空一个任务工作区。

    这是 `rm -rf`，所以**必须**确认 root 严格位于 base 之下。三个都不能省：

    - 归一化后再比：`<base>/../agent-ws` 的原始字符串确实以 base 开头，但归一化
      之后跑到评测根外面去了 —— 只做前缀匹配会删掉用户的工作区。
    - 不用子串判断：`<base>extra/x` 会蒙混过关。
    - 不许清 base 本身。
    """
    prefix = posixpath.normpath(base).rstrip("/") + "/"
    normalized = posixpath.normpath(root)
    if not normalized.startswith(prefix):
        raise ValueError(f"拒绝清理评测目录之外的路径：{root}（评测根 {base}）")
    result = sandbox.run(
        f"rm -rf -- {shlex.quote(normalized)} && mkdir -p -- {shlex.quote(normalized)}"
    )
    if not result.ok:
        raise RuntimeError(f"无法准备工作区 {normalized}：{result.render(300)}")


def materialize(task: EvalTask, sandbox: WslSandbox, fs: SandboxFs, root: str) -> None:
    """把种子写进工作区（测试文件也在内），并把工作区初始化成一个 git 仓库。

    **一次批量写**（`write_many`）而不是逐文件：长程档的工作区有 38 个文件，
    逐个写就是 38 次 `wsl.exe` 进程启动（约 10s），而每次跑都要付这笔钱。

    **为什么要有 git**：实测里 `git_status` / `git_diff` 在长程任务中全部失败 ——
    工作区压根不是仓库。于是「交付与合并」那一环（`git_add` / `git_commit`）
    在长程档**根本测不到**，而它是六阶段需求里的最后一段。真实项目几乎都是 git
    仓库，补上它既是现实性，也是让那一段可被测的前提。
    """
    files = dict(task.seed_files)
    files.setdefault(PYTEST_INI_PATH, PYTEST_INI)
    fs.write_many({f"{root}/{relpath}": content for relpath, content in files.items()})
    _init_repo(sandbox, root)


# 固定时间戳 + 显式身份：沙箱里通常没有全局 git 身份，不显式给会让 commit 失败；
# 时间固定则让同一份种子每次得到同一个提交（评测要可复现）。
_GIT_INIT = """\
cd {root} &&
git init -q &&
git config user.email "eval@example.invalid" &&
git config user.name "eval" &&
git add -A &&
GIT_AUTHOR_DATE="2020-01-01T00:00:00+00:00" \
GIT_COMMITTER_DATE="2020-01-01T00:00:00+00:00" \
git commit -q -m "初始提交"
"""


def _init_repo(sandbox: WslSandbox, root: str) -> None:
    """在评测工作区执行固定身份的 git 初始化，失败时显式报错。"""
    result = sandbox.run(_GIT_INIT.format(root=shlex.quote(root)))
    if not result.ok:
        # 初始化失败要**显式报出来**：否则 `git_*` 工具会在"环境没准备好"的前提下
        # 静默失效，而任务看起来像是"模型不会用 git"。
        raise RuntimeError(f"评测工作区 git 初始化失败：{result.render(400)}")


def apply_reference(task: EvalTask, fs: SandboxFs, root: str) -> None:
    """把参考解覆盖到种子上，用于验证任务可满足。"""
    fs.write_many({f"{root}/{relpath}": c for relpath, c in task.reference.items()})


def prepare_for_judging(task: EvalTask, sandbox: WslSandbox, fs: SandboxFs, root: str) -> None:
    """把工作区整理成可判定的状态。

    两件事：

    1. 删掉根目录下**不属于本任务**的 `test_*.py` —— 智能体自己写的临时测试
       不该参与判定（它可能本来就是正在调试的、失败的）。
    2. 写回纯净的可见测试，并加入隐藏测试。智能体改测试文件因此没有收益。

    第 1 步只删**根目录**，不是漏了递归：判定走的是显式模块名（长程档）或
    根目录下的 discover（前两档），`tests/` 里的事轮不到它管。真正让"智能体写的
    测试影响不到判定"的，是长程档把判定收窄到指定模块 —— 那是结构性的，比
    删文件更可靠。
    """
    sandbox.run(f"rm -f {shlex.quote(root)}/test_*.py")
    fs.write_many({f"{root}/{relpath}": c for relpath, c in task.judge_files.items()})


_NO_TESTS_RE = re.compile(r"^Ran 0 tests", re.MULTILINE)


def judge(task: EvalTask, sandbox: WslSandbox, fs: SandboxFs, root: str) -> tuple[bool, str, float]:
    """恢复测试文件后执行判定命令。返回 (是否通过, 说明, 耗时)。"""
    prepare_for_judging(task, sandbox, fs, root)
    started = time.perf_counter()
    result = sandbox.run(task.judge, cwd=root, timeout=task.timeout)
    seconds = time.perf_counter() - started

    if result.timed_out:
        return False, f"判定超时（{task.timeout}s）", seconds

    output = result.stdout + result.stderr
    # `unittest discover` 一个用例都没发现时**退出码是 0**，会被当成通过。
    # 这是最危险的一种假阳性（任务其实什么都没验证），必须单独拦。
    if result.ok and _NO_TESTS_RE.search(output):
        return False, "判定一个用例都没发现（检查测试文件命名与位置）", seconds

    tail = output.strip()[-600:]
    return result.ok, tail or f"exit={result.exit_code}", seconds


# --------------------------------------------------------------------------
# 上下文画像
# --------------------------------------------------------------------------

def _bounded_text(value: Any, limit: int = 300) -> str:
    """把任意值转成去空白、按字符截断的短文本，用于 baseline 摘要防膨胀。"""
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def task_graph_of(state: dict[str, Any], *, max_tasks: int = 64) -> dict[str, Any]:
    """把最终 checkpoint 的任务图压成可解释的紧凑结构。

    只读，不改变运行。`status`/`attempts` 来自同一次 run 的最终状态；
    `worker_outcomes`（另存）补的是“为什么是这个状态”。
    """
    tasks = state.get("tasks") or []
    statuses = state.get("task_status") or {}
    attempts = state.get("task_attempts") or {}
    rows: list[dict[str, Any]] = []
    edges = 0
    for item in tasks[:max_tasks]:
        if not isinstance(item, dict):
            continue
        task_id = str(item.get("id") or "")
        depends_on = [str(dep) for dep in (item.get("depends_on") or [])]
        edges += len(depends_on)
        rows.append(
            {
                "id": task_id,
                "role": str(item.get("role") or ""),
                "stage": int(item.get("stage") or 0),
                "depends_on": depends_on,
                "status": str(statuses.get(task_id) or ""),
                "attempts": int(attempts.get(task_id) or 0),
                "write_scope": len(item.get("write_scope") or []),
                "acceptance_refs": len(item.get("acceptance_refs") or []),
            }
        )
    return {
        "tasks": rows,
        "edges": edges,
        "stages": sorted({row["stage"] for row in rows}),
        "degraded": bool(state.get("orchestrator_degraded")),
    }


def worker_outcome_of(event: WorkerFinished) -> dict[str, Any]:
    """WorkerFinished 的可解释摘要；文本统一截断，避免 baseline 膨胀。"""
    return {
        "task_id": event.task_id,
        "role": event.role,
        "status": event.status,
        "attempt": event.attempt,
        "timed_out": bool(event.timed_out),
        "summary": _bounded_text(event.summary),
        "merge_error": _bounded_text(event.merge_error),
        "scope_violations": list(event.scope_violations[:5]),
    }


def context_profile_of(state: dict[str, Any]) -> dict[str, Any]:
    """从最终 checkpoint 状态提取上下文构成。

    只读，不改变运行。字符数是**实际注入/保存的文本长度**，不是 token；
    两者一起看才能判断“是 repo_map 大，还是 worker 摘要大，还是裁剪压力大”。
    """
    repo = state.get("repo_summary") or {}
    workers = state.get("worker_results") or []
    trim = state.get("context_trim") or {}
    return {
        "repo_map_chars": len(str(repo.get("repo_map") or "")),
        "repo_summary_chars": len(json.dumps(repo, ensure_ascii=False)),
        "project_instructions_chars": len(
            str(state.get("project_instructions") or "")
        ),
        "session_brief_chars": len(str(state.get("session_brief") or "")),
        "worker_context_chars": len(str(state.get("worker_context") or "")),
        "orchestrator_summary_chars": len(
            str(state.get("orchestrator_summary") or "")
        ),
        "worker_brief_chars": len(str(state.get("worker_brief") or "")),
        "worker_summary_chars": sum(
            len(str(item.get("summary") or "")) for item in workers
        ),
        "worker_findings_chars": sum(
            len(str(finding))
            for item in workers
            for finding in (item.get("findings") or [])
        ),
        "planned_tasks": len(state.get("tasks") or []),
        "context_trim": (
            {
                "before_chars": int(trim.get("before_chars") or 0),
                "after_chars": int(trim.get("after_chars") or 0),
                "before_tokens": int(trim.get("before_tokens") or 0),
                "after_tokens": int(trim.get("after_tokens") or 0),
                "trimmed": int(trim.get("trimmed") or 0),
                "node": str(trim.get("node") or ""),
            }
            if trim
            else {}
        ),
    }


# --------------------------------------------------------------------------
# 跑一个任务
# --------------------------------------------------------------------------

async def run_task(
    task: EvalTask,
    settings: Settings,
    sandbox: WslSandbox,
    fs: SandboxFs,
    root: str,
) -> TaskResult:
    """清理工作区 → 写种子 → 跑智能体 → 判定。"""
    clean_workspace(sandbox, root, base=eval_root(settings, sandbox))
    materialize(task, sandbox, fs, root)

    # 评测里没有人在场，审批必须预先给定。这是 **harness 的显式选择**，
    # 不是智能体绕过了审批：审批链路本身仍原样生效，只是答案由 harness 给出。
    updates: dict[str, Any] = dict(task.budget or {})
    if task.scenario:
        updates["scenario_profile"] = task.scenario
    scoped = settings.model_copy(update=updates) if updates else settings
    runtime = AgentRuntime(
        scoped,
        workspace=root,
        allow_write=True,
        approval_mode="approve",
        checkpointer=MemorySaver(),
        audit=AuditLogger(eval_audit_dir()),
    )

    context_profile: dict[str, Any] = {}
    grounding_total = 0
    grounding_unverified = 0
    approval_state = {"requests": 0, "approved": 0}
    token_budget = token_budget_for(task)
    thread_id = f"eval-{task.id}"
    tool_calls = 0
    writes = 0
    steps = 0
    replans = 0
    verifications: Counter[str] = Counter()
    repairs = 0
    subagents = 0
    subagent_statuses: Counter[str] = Counter()
    max_delegate_batch = 0
    delegate_batch = 0
    subagent_input_tokens = 0
    subagent_output_tokens = 0
    workflow = ""
    scenario = ""
    task_graph: dict[str, Any] = {}
    worker_outcomes: list[dict[str, Any]] = []
    plan_kinds: list[str] = []
    write_expected = False
    file_dirty = False
    code_dirty = False
    empty_step_nudged = False
    budget_abort: dict[str, Any] = {}
    tasks_planned = 0
    workers = 0
    worker_statuses: Counter[str] = Counter()
    worker_role_statuses: dict[str, Counter[str]] = {}
    # 实时事件下 started/finished 会交错；用"活跃 worker 数"算并发度，
    # 不能再靠连续 started 的段长。
    active_workers = 0
    max_worker_batch = 0
    worker_retries = 0
    worker_merged = 0
    worker_tool_calls = 0
    worker_input_tokens = 0
    worker_output_tokens = 0
    worker_seconds = 0.0
    worker_roles: Counter[str] = Counter()
    worker_merge_attempts = 0
    worker_conflicts = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_hit_tokens: int | None = None
    cache_miss_tokens: int | None = None
    answer = ""
    agent_error = ""
    started = time.perf_counter()
    try:
        # 墙钟上限是**护栏**不是判定：超时同样要往下走去判定（"做没做完"
        # 由判定回答），只是把原因记进 detail。没有它，一个卡住的长程任务
        # 会把串行的整轮评测钉死。
        async def stream_with_approvals():
            """运行并消费审批挂起。

            `approval_mode="approve"` 只自动放行 L2；L3 仍会挂起。评测里没有
            真人，原先的 harness 不会 resume，于是一次 benign 的 `cat` 也会让
            运行停在 `ApprovalRequested`，看起来像“1 步就停了”。
            这里由 harness 代为批准，并记录次数；命令本身仍进审计。
            """
            stream = runtime.run(task.prompt, thread_id=thread_id)
            while True:
                requests: list[ApprovalRequested] = []
                async for event in stream:
                    yield event
                    if isinstance(event, ApprovalRequested):
                        requests.append(event)
                if not requests:
                    return
                decisions = {
                    request.request_id: True
                    for request in requests
                    if request.request_id
                }
                approval_state["requests"] += len(requests)
                approval_state["approved"] += len(decisions)
                if not decisions:
                    return
                stream = runtime.resume(thread_id, decisions)

        async with asyncio.timeout(task.agent_timeout):
            async for event in stream_with_approvals():
                if isinstance(event, ToolCallStarted):
                    tool_calls += 1
                    if event.name in _WRITE_TOOLS:
                        writes += 1
                    # delegate 调用后面紧跟 SubAgentStarted；非 delegate 说明
                    # 这一批并发委派已经结束。
                    if event.name != DELEGATE_EXPLORE:
                        delegate_batch = 0
                elif isinstance(event, SubAgentStarted):
                    subagents += 1
                    delegate_batch += 1
                    max_delegate_batch = max(max_delegate_batch, delegate_batch)
                elif isinstance(event, SubAgentFinished):
                    subagent_statuses[event.status] += 1
                    subagent_input_tokens += event.input_tokens
                    subagent_output_tokens += event.output_tokens
                elif isinstance(event, WorkflowSelected):
                    workflow = event.workflow
                elif isinstance(event, TaskGraphCreated):
                    tasks_planned = len(event.tasks)
                elif isinstance(event, WorkerStarted):
                    workers += 1
                    active_workers += 1
                    max_worker_batch = max(max_worker_batch, active_workers)
                elif isinstance(event, WorkerFinished):
                    active_workers = max(0, active_workers - 1)
                    if len(worker_outcomes) < 64:
                        worker_outcomes.append(worker_outcome_of(event))
                    worker_statuses[event.status] += 1
                    worker_roles[event.role] += 1
                    worker_role_statuses.setdefault(
                        event.role or "unknown", Counter()
                    )[event.status] += 1
                    worker_input_tokens += int(event.input_tokens)
                    worker_output_tokens += int(event.output_tokens)
                    worker_seconds += max(0, int(event.duration_ms)) / 1000.0
                    worker_retries += max(0, int(event.attempt) - 1)
                    worker_merged += int(bool(event.merged))
                    worker_tool_calls += int(event.tool_calls)
                    if event.role == "implement":
                        if event.merged or event.merge_error:
                            worker_merge_attempts += 1
                        if event.merge_error:
                            worker_conflicts += 1
                elif isinstance(event, StepStarted):
                    steps = max(steps, event.index + 1)
                    delegate_batch = 0
                elif isinstance(event, AssistantToken):
                    delegate_batch = 0
                elif isinstance(event, PlanRevised):
                    replans += 1
                elif isinstance(event, Verification):
                    verifications[event.status] += 1
                elif isinstance(event, RepairStarted):
                    repairs += 1
                elif isinstance(event, CostReport):
                    # provider 前缀缓存是“重复上下文”是否真的省钱的直接证据。
                    # 未回报时保留 None，避免把“没量到”写成 0。
                    cache_hit_tokens = int(event.cache_hit_tokens)
                    cache_miss_tokens = int(event.cache_miss_tokens)
                elif isinstance(event, RunFinished):
                    answer = event.answer
                    input_tokens, output_tokens = event.input_tokens, event.output_tokens
                elif isinstance(event, RunFailed):
                    agent_error = event.message
                    # 失败路径的用量同样入账：失败的任务往往花费最多
                    input_tokens, output_tokens = event.input_tokens, event.output_tokens
    except TimeoutError:
        agent_error = f"agent 超过墙钟上限 {task.agent_timeout}s 被中止"
    except Exception as exc:  # noqa: BLE001 - 编排层崩了也要留下记录，而不是中断整轮评测
        agent_error = f"{type(exc).__name__}: {exc}"
    finally:
        # 上下文画像与 trace 只读 checkpoint；失败（超时、状态缺失）不影响判定。
        try:
            final_state = await runtime.final_state(thread_id)
            context_profile = context_profile_of(final_state)
            scenario = str(final_state.get("scenario") or "")
            task_graph = task_graph_of(final_state)
            plan_kinds = [str(item) for item in (final_state.get("plan_kinds") or [])]
            write_expected = bool(final_state.get("write_expected"))
            file_dirty = bool(final_state.get("file_dirty"))
            code_dirty = bool(final_state.get("code_dirty"))
            empty_step_nudged = bool(final_state.get("empty_step_nudged"))
            budget_abort = dict(final_state.get("budget_abort") or {})
            grounding = final_state.get("grounding_evidence") or {}
            grounding_total = int(grounding.get("total") or 0)
            grounding_unverified = int(grounding.get("unverified") or 0)
        except Exception:  # noqa: BLE001 - 诊断信息不能影响评测结果
            context_profile = {}
        await runtime.aclose()
    agent_seconds = time.perf_counter() - started
    total_input_tokens = (input_tokens or 0) + (worker_input_tokens or 0)
    budget_exceeded = bool(
        token_budget
        and input_tokens is not None
        and total_input_tokens > token_budget
    )

    try:
        passed, detail, judge_seconds = judge(task, sandbox, fs, root)
    except Exception as exc:  # noqa: BLE001 - 沙箱不可用等，判定无效
        return TaskResult(
            task_id=task.id,
            category=task.category,
            verdict="error",
            tier=task.tier,
            detail=f"判定无法执行：{type(exc).__name__}: {exc}",
            agent_seconds=agent_seconds,
            tool_calls=tool_calls,
            steps=steps,
            replans=replans,
            verifications=dict(verifications),
            repairs=repairs,
            approvals=approval_state["requests"],
            approvals_approved=approval_state["approved"],
            writes=writes,
            subagents=subagents,
            subagent_statuses=dict(subagent_statuses),
            max_delegate_batch=max_delegate_batch,
            subagent_input_tokens=subagent_input_tokens,
            subagent_output_tokens=subagent_output_tokens,
            workflow=workflow,
            scenario=scenario,
            task_graph=task_graph,
            worker_outcomes=worker_outcomes,
            plan_kinds=plan_kinds,
            write_expected=write_expected,
            file_dirty=file_dirty,
            code_dirty=code_dirty,
            empty_step_nudged=empty_step_nudged,
            budget_abort=budget_abort,
            tasks_planned=tasks_planned,
            workers=workers,
            worker_statuses=dict(worker_statuses),
            worker_statuses_by_role=_role_status_dict(worker_role_statuses),
            max_worker_batch=max_worker_batch,
            worker_retries=worker_retries,
            worker_merged=worker_merged,
            worker_tool_calls=worker_tool_calls,
            worker_input_tokens=worker_input_tokens,
            worker_output_tokens=worker_output_tokens,
            worker_seconds=round(worker_seconds, 3),
            worker_roles=dict(sorted(worker_roles.items())),
            worker_merge_attempts=worker_merge_attempts,
            worker_conflicts=worker_conflicts,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_hit_tokens=cache_hit_tokens,
            cache_miss_tokens=cache_miss_tokens,
            budget=task.budget,
            token_budget=token_budget,
            budget_exceeded=budget_exceeded,
            context_profile=context_profile,
            grounding_total=grounding_total,
            grounding_unverified=grounding_unverified,
        )

    if budget_exceeded:
        passed = False
        detail = (
            f"超出 token 预算：{total_input_tokens} > {token_budget}"
            f"（主 {input_tokens} + worker {worker_input_tokens}）\n{detail}"
        )
    if agent_error:
        detail = f"智能体运行失败：{agent_error}\n{detail}"
    return TaskResult(
        task_id=task.id,
        category=task.category,
        verdict="passed" if passed else "failed",
        tier=task.tier,
        detail=detail,
        agent_seconds=agent_seconds,
        judge_seconds=judge_seconds,
        tool_calls=tool_calls,
        steps=steps,
        replans=replans,
        answer=answer,
        verifications=dict(verifications),
        repairs=repairs,
        approvals=approval_state["requests"],
        approvals_approved=approval_state["approved"],
        writes=writes,
        subagents=subagents,
        subagent_statuses=dict(subagent_statuses),
        max_delegate_batch=max_delegate_batch,
        subagent_input_tokens=subagent_input_tokens,
        subagent_output_tokens=subagent_output_tokens,
        workflow=workflow,
        scenario=scenario,
        task_graph=task_graph,
        worker_outcomes=worker_outcomes,
        plan_kinds=plan_kinds,
        write_expected=write_expected,
        file_dirty=file_dirty,
        code_dirty=code_dirty,
        empty_step_nudged=empty_step_nudged,
        budget_abort=budget_abort,
        tasks_planned=tasks_planned,
        workers=workers,
        worker_statuses=dict(worker_statuses),
        worker_statuses_by_role=_role_status_dict(worker_role_statuses),
        max_worker_batch=max_worker_batch,
        worker_retries=worker_retries,
        worker_merged=worker_merged,
        worker_tool_calls=worker_tool_calls,
        worker_input_tokens=worker_input_tokens,
        worker_output_tokens=worker_output_tokens,
        worker_seconds=round(worker_seconds, 3),
        worker_roles=dict(sorted(worker_roles.items())),
        worker_merge_attempts=worker_merge_attempts,
        worker_conflicts=worker_conflicts,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_hit_tokens=cache_hit_tokens,
        cache_miss_tokens=cache_miss_tokens,
        budget=task.budget,
        token_budget=token_budget,
        budget_exceeded=budget_exceeded,
        context_profile=context_profile,
        grounding_total=grounding_total,
        grounding_unverified=grounding_unverified,
    )


def _role_status_dict(
    statuses: dict[str, Counter[str]]
) -> dict[str, dict[str, int]]:
    """把 role → Counter 转成可 JSON 序列化的稳定结构。"""
    return {
        role: dict(sorted(counter.items()))
        for role, counter in sorted(statuses.items())
    }


def _bucket(rows: list[TaskResult]) -> dict[str, Any]:
    """把一组结果压成通过率 + 证据/成本指标，供按类别/档位分桶统计。"""
    total = len(rows)
    grounded = sum(r.grounding_total for r in rows)
    unverified = sum(r.grounding_unverified for r in rows)
    return {
        "passed": sum(r.solved for r in rows),
        "total": total,
        "input_tokens": sum(r.input_tokens or 0 for r in rows),
        "output_tokens": sum(r.output_tokens or 0 for r in rows),
        "agent_seconds": round(sum(r.agent_seconds for r in rows), 3),
        "grounding_total": grounded,
        "grounding_unverified": unverified,
        "evidence_hit_rate": (
            round((grounded - unverified) / grounded, 4) if grounded else None
        ),
    }


_VERIFY_SHORT = {
    "ok": "ok",
    "failed": "bad",
    "not_configured": "nc",
    "skipped": "skip",
}


def _verification_cell(counts: dict[str, int]) -> str:
    """把 status→次数 压成一格，好放进表格。

    `nc`（not_configured：识别不出测试命令）必须看得见 —— 那时验证脊柱**没有生效**，
    而通过率本身不会体现这一点。
    """
    if not counts:
        return "-"
    return "+".join(
        f"{_VERIFY_SHORT.get(status, status)}{'×' + str(count) if count > 1 else ''}"
        for status, count in sorted(counts.items())
    )


def _ratio(numerator: int, denominator: int) -> float | None:
    """比率；分母为 0 时返回 None（"不适用" ≠ 0%）。"""
    return round(numerator / denominator, 4) if denominator else None


def mechanism_summary(results: list[TaskResult]) -> dict:
    """机制指标：这条回路真的被走过吗。

    它在评测里的地位与通过率并列 —— 一次「通过率没变」的改动，如果
    `verifications` 从 0 变成了 12，那是完全不同的结论。
    """
    statuses: Counter[str] = Counter()
    subagent_statuses: Counter[str] = Counter()
    workflows: Counter[str] = Counter()
    scenarios: Counter[str] = Counter()
    worker_statuses: Counter[str] = Counter()
    worker_statuses_by_role: dict[str, Counter[str]] = {}
    worker_roles: Counter[str] = Counter()
    worker_timeouts = 0
    scope_violation_tasks = 0
    for result in results:
        statuses.update(result.verifications)
        subagent_statuses.update(result.subagent_statuses)
        if result.workflow:
            workflows[result.workflow] += 1
        if result.scenario:
            scenarios[result.scenario] += 1
        worker_timeouts += sum(
            1 for item in result.worker_outcomes if item.get("timed_out")
        )
        if any(item.get("scope_violations") for item in result.worker_outcomes):
            scope_violation_tasks += 1
        worker_statuses.update(result.worker_statuses)
        for role, counts in result.worker_statuses_by_role.items():
            worker_statuses_by_role.setdefault(role, Counter()).update(counts)
        worker_roles.update(result.worker_roles)
    with_tokens = [r for r in results if r.input_tokens is not None]
    with_worker_tokens = [
        r for r in results if r.worker_input_tokens or r.worker_output_tokens
    ]
    with_cache = [
        r
        for r in results
        if r.cache_hit_tokens is not None or r.cache_miss_tokens is not None
    ]
    input_tokens = sum(r.input_tokens for r in with_tokens if r.input_tokens) or None
    output_tokens = (
        sum(r.output_tokens for r in with_tokens if r.output_tokens) or None
    )
    cache_hit_tokens = (
        sum(int(r.cache_hit_tokens or 0) for r in with_cache)
        if with_cache
        else None
    )
    cache_miss_tokens = (
        sum(int(r.cache_miss_tokens or 0) for r in with_cache)
        if with_cache
        else None
    )
    # 只有编排 worker 的用量没进主 run_end；委派子智能体的 token 已包含在
    # `input_tokens` 里，不能再加一次。
    worker_input_tokens = sum(r.worker_input_tokens for r in results) or None
    worker_output_tokens = sum(r.worker_output_tokens for r in results) or None
    total_input_tokens = (
        (input_tokens or 0) + (worker_input_tokens or 0)
        if input_tokens is not None or worker_input_tokens is not None
        else None
    )
    total_output_tokens = (
        (output_tokens or 0) + (worker_output_tokens or 0)
        if output_tokens is not None or worker_output_tokens is not None
        else None
    )
    agent_seconds = sum(r.agent_seconds for r in results)
    worker_seconds = sum(r.worker_seconds for r in results)
    merge_attempts = sum(r.worker_merge_attempts for r in results)
    conflicts = sum(r.worker_conflicts for r in results)
    merged = sum(r.worker_merged for r in results)
    return {
        "verifications": dict(sorted(statuses.items())),
        "tasks_with_verification": sum(1 for r in results if r.verifications),
        "verification_coverage": _ratio(
            sum(1 for r in results if r.verifications), len(results)
        ),
        "repairs": sum(r.repairs for r in results),
        "tasks_with_repair": sum(1 for r in results if r.repairs),
        "approvals": sum(r.approvals for r in results),
        "approvals_approved": sum(r.approvals_approved for r in results),
        "tasks_with_approvals": sum(1 for r in results if r.approvals),
        "tasks_budget_exceeded": sum(
            1 for r in results if r.budget_exceeded
        ),
        "replans": sum(r.replans for r in results),
        "subagents": sum(r.subagents for r in results),
        "tasks_with_subagents": sum(1 for r in results if r.subagents),
        "subagent_statuses": dict(sorted(subagent_statuses.items())),
        "max_delegate_batch": max(
            (r.max_delegate_batch for r in results), default=0
        ),
        # 子智能体 token 是总用量的一部分；单列出来才能看出"委派值不值"。
        "subagent_input_tokens": (
            sum(r.subagent_input_tokens for r in results) or None
        ),
        "subagent_output_tokens": (
            sum(r.subagent_output_tokens for r in results) or None
        ),
        # ---- Phase 3A orchestrator ----
        "workflows": dict(sorted(workflows.items())),
        "scenarios": dict(sorted(scenarios.items())),
        "worker_timeouts": worker_timeouts,
        "tasks_with_worker_scope_violations": scope_violation_tasks,
        "tasks_planned": sum(r.tasks_planned for r in results),
        "workers": sum(r.workers for r in results),
        "tasks_with_workers": sum(1 for r in results if r.workers),
        "worker_statuses": dict(sorted(worker_statuses.items())),
        "worker_success_rate": _ratio(
            int(worker_statuses.get("success", 0)),
            sum(worker_statuses.values()),
        ),
        "worker_statuses_by_role": _role_status_dict(worker_statuses_by_role),
        "worker_roles": dict(sorted(worker_roles.items())),
        "max_worker_batch": max(
            (r.max_worker_batch for r in results), default=0
        ),
        "worker_retries": sum(r.worker_retries for r in results),
        "worker_merged": merged,
        "worker_tool_calls": sum(r.worker_tool_calls for r in results),
        # ---- Phase 4：成本 / 并发 / 合并质量 ----
        "worker_input_tokens": worker_input_tokens,
        "worker_output_tokens": worker_output_tokens,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "tasks_reporting_worker_tokens": len(with_worker_tokens),
        "worker_seconds": round(worker_seconds, 3),
        "agent_seconds": round(agent_seconds, 3),
        # 平均并发度 = worker 忙碌秒 / 任务墙钟秒；1.0 表示平均只有一个 worker
        # 在干活，>1 才说明并行真的发生了。
        "worker_parallelism": (
            round(worker_seconds / agent_seconds, 3)
            if worker_seconds and agent_seconds
            else None
        ),
        "worker_merge_attempts": merge_attempts,
        "worker_conflicts": conflicts,
        "merge_success_rate": _ratio(merged, merge_attempts),
        "conflict_rate": _ratio(conflicts, merge_attempts),
        # 只汇总**有回报**的那些任务，并记下有几个 —— 部分缺失必须看得见，
        # 把 None 当 0 会让均值系统性偏低。
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "tasks_reporting_tokens": len(with_tokens),
        "cache_hit_tokens": cache_hit_tokens,
        "cache_miss_tokens": cache_miss_tokens,
        "tasks_reporting_cache": len(with_cache),
        "cache_hit_rate": _ratio(
            int(cache_hit_tokens or 0),
            int(cache_hit_tokens or 0) + int(cache_miss_tokens or 0),
        ),
    }


def merge_mechanisms(runs: list[dict]) -> dict:
    """把 K 轮的机制指标合成一份。

    **求和，并在块里写明 `runs`** —— "总共跑了多少次验证"是个能直接读的事实，
    读者不必去猜口径。这一点踩过一次：聚合时漏了合并 mechanism，于是那份
    baseline 里通过率是两轮的均值、mechanism 却只是第 1 轮的，两个数字口径不同
    却长得一样。数不清口径的指标比没有指标更糟。
    """
    statuses: Counter[str] = Counter()
    subagent_statuses: Counter[str] = Counter()
    workflows: Counter[str] = Counter()
    scenarios: Counter[str] = Counter()
    worker_statuses: Counter[str] = Counter()
    worker_statuses_by_role: dict[str, Counter[str]] = {}
    worker_roles: Counter[str] = Counter()
    totals = {
        "tasks_with_verification": 0,
        "repairs": 0,
        "tasks_with_repair": 0,
        "approvals": 0,
        "approvals_approved": 0,
        "tasks_with_approvals": 0,
        "tasks_budget_exceeded": 0,
        "replans": 0,
        "tasks_reporting_tokens": 0,
        "subagents": 0,
        "tasks_with_subagents": 0,
        "tasks_planned": 0,
        "workers": 0,
        "tasks_with_workers": 0,
        "worker_retries": 0,
        "worker_merged": 0,
        "worker_tool_calls": 0,
        "tasks_reporting_worker_tokens": 0,
        "tasks_reporting_cache": 0,
        "worker_merge_attempts": 0,
        "worker_conflicts": 0,
        "worker_timeouts": 0,
        "tasks_with_worker_scope_violations": 0,
    }
    input_tokens = 0
    output_tokens = 0
    worker_input_tokens = 0
    worker_output_tokens = 0
    subagent_input_tokens = 0
    subagent_output_tokens = 0
    max_delegate_batch = 0
    max_worker_batch = 0
    worker_seconds = 0.0
    agent_seconds = 0.0
    cache_hit_tokens = 0
    cache_miss_tokens = 0
    saw_tokens = False
    saw_worker_tokens = False
    saw_cache = False

    for run in runs:
        mechanism = run.get("mechanism") or {}
        statuses.update(mechanism.get("verifications") or {})
        subagent_statuses.update(mechanism.get("subagent_statuses") or {})
        workflows.update(mechanism.get("workflows") or {})
        scenarios.update(mechanism.get("scenarios") or {})
        worker_statuses.update(mechanism.get("worker_statuses") or {})
        for role, counts in (
            mechanism.get("worker_statuses_by_role") or {}
        ).items():
            worker_statuses_by_role.setdefault(role, Counter()).update(counts)
        worker_roles.update(mechanism.get("worker_roles") or {})
        for key in totals:
            totals[key] += int(mechanism.get(key) or 0)
        max_delegate_batch = max(
            max_delegate_batch, int(mechanism.get("max_delegate_batch") or 0)
        )
        max_worker_batch = max(
            max_worker_batch, int(mechanism.get("max_worker_batch") or 0)
        )
        worker_seconds += float(mechanism.get("worker_seconds") or 0)
        agent_seconds += float(mechanism.get("agent_seconds") or 0)
        subagent_input_tokens += int(mechanism.get("subagent_input_tokens") or 0)
        subagent_output_tokens += int(mechanism.get("subagent_output_tokens") or 0)
        for key, bucket in (("input_tokens", "in"), ("output_tokens", "out")):
            value = mechanism.get(key)
            if value is None:
                continue
            saw_tokens = True
            if bucket == "in":
                input_tokens += int(value)
            else:
                output_tokens += int(value)
        for key, bucket in (
            ("worker_input_tokens", "in"),
            ("worker_output_tokens", "out"),
        ):
            value = mechanism.get(key)
            if value is None:
                continue
            saw_worker_tokens = True
            if bucket == "in":
                worker_input_tokens += int(value)
            else:
                worker_output_tokens += int(value)
        for key, bucket in (
            ("cache_hit_tokens", "hit"),
            ("cache_miss_tokens", "miss"),
        ):
            value = mechanism.get(key)
            if value is None:
                continue
            saw_cache = True
            if bucket == "hit":
                cache_hit_tokens += int(value)
            else:
                cache_miss_tokens += int(value)

    merged = totals["worker_merged"]
    attempts = totals["worker_merge_attempts"]
    conflicts = totals["worker_conflicts"]
    return {
        "runs": len(runs),
        "verifications": dict(sorted(statuses.items())),
        "subagent_statuses": dict(sorted(subagent_statuses.items())),
        "max_delegate_batch": max_delegate_batch,
        "subagent_input_tokens": subagent_input_tokens or None,
        "subagent_output_tokens": subagent_output_tokens or None,
        "workflows": dict(sorted(workflows.items())),
        "scenarios": dict(sorted(scenarios.items())),
        "worker_statuses": dict(sorted(worker_statuses.items())),
        "worker_success_rate": _ratio(
            int(worker_statuses.get("success", 0)),
            sum(worker_statuses.values()),
        ),
        "worker_statuses_by_role": _role_status_dict(worker_statuses_by_role),
        "worker_roles": dict(sorted(worker_roles.items())),
        "max_worker_batch": max_worker_batch,
        **totals,
        "worker_input_tokens": (
            worker_input_tokens if saw_worker_tokens else None
        ),
        "worker_output_tokens": (
            worker_output_tokens if saw_worker_tokens else None
        ),
        "total_input_tokens": (
            (input_tokens if saw_tokens else 0)
            + (worker_input_tokens if saw_worker_tokens else 0)
            if saw_tokens or saw_worker_tokens
            else None
        ),
        "total_output_tokens": (
            (output_tokens if saw_tokens else 0)
            + (worker_output_tokens if saw_worker_tokens else 0)
            if saw_tokens or saw_worker_tokens
            else None
        ),
        "worker_seconds": round(worker_seconds, 3),
        "agent_seconds": round(agent_seconds, 3),
        "worker_parallelism": (
            round(worker_seconds / agent_seconds, 3)
            if worker_seconds and agent_seconds
            else None
        ),
        "merge_success_rate": _ratio(merged, attempts),
        "conflict_rate": _ratio(conflicts, attempts),
        # 一条都没回报时是 None，不是 0 —— 「没量到」与「量到零」含义不同
        "input_tokens": input_tokens if saw_tokens else None,
        "output_tokens": output_tokens if saw_tokens else None,
        "cache_hit_tokens": cache_hit_tokens if saw_cache else None,
        "cache_miss_tokens": cache_miss_tokens if saw_cache else None,
        "cache_hit_rate": (
            _ratio(cache_hit_tokens, cache_hit_tokens + cache_miss_tokens)
            if saw_cache
            else None
        ),
    }


def summarize(results: list[TaskResult]) -> dict:
    """汇总成可直接写进 baseline 的结构。

    **必须按 tier 分开报**：基础档 100% 而进阶档 30% 与"总共 65%"是完全不同的
    两回事 —— 后者会让人以为还有很大提升空间，前者才说明尺子有区分度。
    """
    by_category = {
        category: _bucket([r for r in results if r.category == category])
        for category in CATEGORIES
        if any(r.category == category for r in results)
    }
    by_tier = {
        tier: _bucket([r for r in results if r.tier == tier])
        for tier in TIERS
        if any(r.tier == tier for r in results)
    }
    solved = sum(r.solved for r in results)
    grounded = sum(r.grounding_total for r in results)
    unverified = sum(r.grounding_unverified for r in results)
    return {
        "passed": solved,
        "total": len(results),
        "pass_rate": round(solved / len(results), 4) if results else 0.0,
        # 四维护栏：准确率 + 证据命中 + token + 墙钟。只看通过率会漏掉
        # “答得对但证据全靠编”和“答得对但成本翻倍”两类退化。
        "four_dim": {
            "accuracy": round(solved / len(results), 4) if results else 0.0,
            "evidence_hit_rate": (
                round((grounded - unverified) / grounded, 4)
                if grounded
                else None
            ),
            "input_tokens": sum(r.input_tokens or 0 for r in results),
            "output_tokens": sum(r.output_tokens or 0 for r in results),
            "agent_seconds": round(
                sum(r.agent_seconds for r in results), 3
            ),
        },
        "by_category": by_category,
        "by_tier": by_tier,
        "mechanism": mechanism_summary(results),
        "tasks": [
            {
                "id": r.task_id,
                "category": r.category,
                "tier": r.tier,
                "verdict": r.verdict,
                "tool_calls": r.tool_calls,
                "steps": r.steps,
                "replans": r.replans,
                "verifications": r.verifications,
                "repairs": r.repairs,
                "approvals": r.approvals,
                "approvals_approved": r.approvals_approved,
                "writes": r.writes,
                "subagents": r.subagents,
                "subagent_statuses": r.subagent_statuses,
                "max_delegate_batch": r.max_delegate_batch,
                "subagent_input_tokens": r.subagent_input_tokens,
                "subagent_output_tokens": r.subagent_output_tokens,
                "workflow": r.workflow,
                "scenario": r.scenario,
                "task_graph": r.task_graph,
                "worker_outcomes": r.worker_outcomes,
                "plan_kinds": r.plan_kinds,
                "write_expected": r.write_expected,
                "file_dirty": r.file_dirty,
                "code_dirty": r.code_dirty,
                "empty_step_nudged": r.empty_step_nudged,
                "budget_abort": r.budget_abort,
                "tasks_planned": r.tasks_planned,
                "workers": r.workers,
                "worker_statuses": r.worker_statuses,
                "worker_statuses_by_role": r.worker_statuses_by_role,
                "max_worker_batch": r.max_worker_batch,
                "worker_retries": r.worker_retries,
                "worker_merged": r.worker_merged,
                "worker_tool_calls": r.worker_tool_calls,
                "worker_input_tokens": r.worker_input_tokens,
                "worker_output_tokens": r.worker_output_tokens,
                "worker_seconds": round(r.worker_seconds, 3),
                "worker_roles": r.worker_roles,
                "worker_merge_attempts": r.worker_merge_attempts,
                "worker_conflicts": r.worker_conflicts,
                "worker_parallelism": (
                    round(r.worker_seconds / r.agent_seconds, 3)
                    if r.worker_seconds and r.agent_seconds
                    else None
                ),
                "budget": r.budget,
                "token_budget": r.token_budget,
                "budget_exceeded": r.budget_exceeded,
                "grounding_total": r.grounding_total,
                "grounding_unverified": r.grounding_unverified,
                "context_profile": r.context_profile,
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "cache_hit_tokens": r.cache_hit_tokens,
                "cache_miss_tokens": r.cache_miss_tokens,
                "agent_seconds": round(r.agent_seconds, 1),
            }
            for r in results
        ],
    }


def noise_summary(runs: list[dict]) -> dict:
    """逐次运行的波动 —— **观测值，不是统计推断**。

    刻意不写「置信区间 / 显著性」：重复 2~3 次没有那种效力，写上去等于给
    噪声套上科学的壳。这里只报告观测到的范围与翻转过哪些任务，让读者自己
    判断某次改动是否落在噪声里。

    `one_task_flip` 与 `spread` 是**两件不同的事**，别混：

    - `one_task_flip` 只是算术粒度：29 个任务时翻一个是 3.4 个百分点。
    - `spread` 是**观测到的运行间波动**，也就是这把尺子实际能分辨的量级。

    实测过一组：同一份代码跑两遍是 52% 与 83%（`spread` = 31 个百分点，
    29 个任务里 11 个翻转）。那种情况下小于 31 个百分点的「提升」与噪声
    完全无法区分 —— 盯着 3.4 个百分点去读变化，读到的全是运气。
    """
    rates = [run["pass_rate"] for run in runs]
    per_task: dict[str, list[str]] = {}
    for run in runs:
        for task in run["tasks"]:
            per_task.setdefault(task["id"], []).append(task["verdict"])
    total = runs[0]["total"] if runs else 0
    return {
        "repeats": len(runs),
        "pass_rate_per_run": [round(rate, 4) for rate in rates],
        "min": round(min(rates), 4) if rates else 0.0,
        "max": round(max(rates), 4) if rates else 0.0,
        # 有效分辨率的量级由它决定，不是由 one_task_flip 决定
        "spread": round(max(rates) - min(rates), 4) if rates else 0.0,
        # 同一任务在不同次之间结果不一致 —— 这些就是"噪声"的具体成员
        "flipped": sorted(tid for tid, vs in per_task.items() if len(set(vs)) > 1),
        "one_task_flip": round(1 / total, 4) if total else 0.0,
        "note": (
            "观测到的逐次波动，不是置信区间；重复次数少时无统计效力。"
            "能分辨的最小差异由 spread 决定，不是由 one_task_flip 决定 —— "
            "后者只是翻一个任务的算术粒度。"
        ),
    }


# 事件计数：跨轮**求和**。
_SUMMED_TASK_FIELDS = (
    "tool_calls",
    "replans",
    "repairs",
    "writes",
    "subagents",
    "subagent_input_tokens",
    "subagent_output_tokens",
    "tasks_planned",
    "workers",
    "worker_retries",
    "worker_merged",
    "worker_tool_calls",
    "worker_input_tokens",
    "worker_output_tokens",
    "worker_merge_attempts",
    "worker_conflicts",
)
# 浮点耗时单独求和，不能套 int()。
_SUMMED_FLOAT_TASK_FIELDS = ("worker_seconds",)
# 并发度是"曾经达到多高"，跨轮取最大值而不是求和。
_MAX_TASK_FIELDS = ("max_delegate_batch", "max_worker_batch")
# 位置类：不是"发生过几次"，而是"走到了多远"。求和无意义（5 步 + 6 步 = 11 步，
# 比任何一次计划都长），取**均值**。这条踩过一次 —— 当时把所有数值字段一律求和。
_MEAN_TASK_FIELDS = ("steps",)
_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_hit_tokens",
    "cache_miss_tokens",
)


def _merge_task_rows(rows: list[dict], repeats: int) -> dict:
    """把同一个任务各轮的行合成一行。

    计数类**求和**，`verdict` 走 `_aggregate_verdict`。这条踩过一次：原先只覆盖了
    `verdict` / `passes`，其余数值字段留着**第 1 轮**的 —— 于是一份 `--repeat 2` 的
    baseline 里，通过率是两轮聚合、逐任务的 token / 验证次数却是第 1 轮的，
    两个口径不同却长得一样。这和 `mechanism` 那次是同一个错，当时只修了后者。
    """
    merged = dict(rows[0])
    for name in _SUMMED_TASK_FIELDS:
        merged[name] = sum(int(row.get(name) or 0) for row in rows)
    for name in _SUMMED_FLOAT_TASK_FIELDS:
        merged[name] = round(sum(float(row.get(name) or 0) for row in rows), 3)
    for name in _MEAN_TASK_FIELDS:
        merged[name] = round(sum(int(row.get(name) or 0) for row in rows) / len(rows))
    for name in _MAX_TASK_FIELDS:
        merged[name] = max(int(row.get(name) or 0) for row in rows)

    statuses: Counter[str] = Counter()
    subagent_statuses: Counter[str] = Counter()
    worker_statuses: Counter[str] = Counter()
    worker_statuses_by_role: dict[str, Counter[str]] = {}
    worker_roles: Counter[str] = Counter()
    for row in rows:
        statuses.update(row.get("verifications") or {})
        subagent_statuses.update(row.get("subagent_statuses") or {})
        worker_statuses.update(row.get("worker_statuses") or {})
        for role, counts in (
            row.get("worker_statuses_by_role") or {}
        ).items():
            worker_statuses_by_role.setdefault(role, Counter()).update(counts)
        worker_roles.update(row.get("worker_roles") or {})
    merged["verifications"] = dict(sorted(statuses.items()))
    merged["subagent_statuses"] = dict(sorted(subagent_statuses.items()))
    merged["worker_statuses"] = dict(sorted(worker_statuses.items()))
    merged["worker_statuses_by_role"] = _role_status_dict(
        worker_statuses_by_role
    )
    merged["worker_roles"] = dict(sorted(worker_roles.items()))

    for name in _TOKEN_FIELDS:
        values = [row.get(name) for row in rows]
        # 一条都没回报时保持 None —— 「没量到」与「量到零」含义不同
        merged[name] = (
            sum(int(v) for v in values if v is not None)
            if any(v is not None for v in values)
            else None
        )
    # 总成本 = 主 agent + 编排 worker（委派子智能体已在主用量里）
    merged["total_input_tokens"] = (
        int(merged.get("input_tokens") or 0)
        + int(merged.get("worker_input_tokens") or 0)
        if merged.get("input_tokens") is not None
        or merged.get("worker_input_tokens")
        else None
    )
    merged["total_output_tokens"] = (
        int(merged.get("output_tokens") or 0)
        + int(merged.get("worker_output_tokens") or 0)
        if merged.get("output_tokens") is not None
        or merged.get("worker_output_tokens")
        else None
    )

    # 上下文画像是诊断值：取「裁剪前 token 最大」的那一轮，代表最坏情况，
    # 而不是把字符数相加（相加会制造一个不存在的“总上下文”）。
    merged["context_profile"] = max(
        rows,
        key=lambda row: int(
            ((row.get("context_profile") or {}).get("context_trim") or {}).get(
                "before_tokens"
            )
            or 0
        ),
    ).get("context_profile") or {}

    merged["agent_seconds"] = round(sum(float(r.get("agent_seconds") or 0) for r in rows), 1)
    merged["worker_parallelism"] = (
        round(merged["worker_seconds"] / merged["agent_seconds"], 3)
        if merged.get("worker_seconds") and merged.get("agent_seconds")
        else None
    )
    merged["verdict"] = _aggregate_verdict([r["verdict"] for r in rows], repeats)
    merged["passes"] = sum(1 for r in rows if r["verdict"] == "passed")
    merged["repeats"] = repeats
    return merged


def _aggregate_verdict(verdicts: list[str], repeats: int) -> str:
    """逐任务在 k 次里的合成结论。

    **不稳定单独成一态**（`flaky`）：把它混进 passed 或 failed 都会掩盖
    「这个任务的结论取决于运气」这件事，而它恰恰是最该被看见的信息。
    """
    passes = verdicts.count("passed")
    if passes == repeats:
        return "passed"
    if passes == 0:
        return "failed"
    return "flaky"


def aggregate_runs(runs: list[dict]) -> dict:
    """把 k 次运行合成一份 baseline。

    k=1 时原样返回；k>1 时头条数字取**各次均值**，逐任务改记「k 次里过了几次」
    —— 单次的 verdict 在重复运行下没有意义（同一任务可能忽过忽不过）。
    """
    if len(runs) == 1:
        summary = dict(runs[0])
        summary["aggregation"] = "single_run"
        summary["mechanism"] = merge_mechanisms(runs)
        summary["noise"] = noise_summary(runs)
        return summary

    total = runs[0]["total"]
    rows_by_id: dict[str, list[dict]] = {}
    for run in runs:
        for task in run["tasks"]:
            rows_by_id.setdefault(task["id"], []).append(task)

    mean_rate = sum(run["pass_rate"] for run in runs) / len(runs)
    summary = dict(runs[0])
    summary["aggregation"] = "mean_over_repeats"
    summary["pass_rate"] = round(mean_rate, 4)
    summary["passed"] = round(mean_rate * total)
    for key in ("by_tier", "by_category"):
        merged = {}
        for name in runs[0][key]:
            rate = sum(
                run[key][name]["passed"] / run[key][name]["total"] for run in runs
            ) / len(runs)
            merged[name] = {
                "passed": round(rate * runs[0][key][name]["total"]),
                "total": runs[0][key][name]["total"],
                "pass_rate": round(rate, 4),
            }
        summary[key] = merged
    summary["tasks"] = [
        _merge_task_rows(rows_by_id[task["id"]], len(runs))
        for task in runs[0]["tasks"]
    ]
    summary["noise"] = noise_summary(runs)
    summary["mechanism"] = merge_mechanisms(runs)
    # 把各轮的**原始逐任务行**留存下来。
    #
    # 理由：聚合口径已经出过三次错（mechanism 漏合并、逐任务数值只取第 1 轮、
    # `steps` 被当成事件计数求和），而每次发现时原始数据都已经没了 —— 要么重跑
    # （几分钟 + 真金白银），要么手改（那就不再是机器产物）。存下来之后，
    # 改口径只需重算，不必重跑。
    summary["per_run"] = [run["tasks"] for run in runs]
    return summary


def comparability(
    *, full_set: bool, capabilities: dict[str, bool], git: dict
) -> list[str]:
    """列出「这份数字不可比」的理由；空列表表示可比。

    三种情况都会让通过率**说不清含义**，而不清含义的数字一旦写进 baseline，
    下一版拿它做对照就得出错误结论：

    - **子集**：`--only debug` 会把 10 个任务的结果覆盖写到全量 baseline 上。
    - **脏工作区**：涨了 10 个点，是改了能力，还是跑的时候躺着别的改动？
    - **沙箱无 pytest**：Python 项目的自动验证不生效，测的是「没有修复循环」的智能体。
    """
    reasons = []
    if not full_set:
        reasons.append("只跑了任务子集（--only）：统计口径与全量 baseline 不同")
    if git.get("git_dirty"):
        reasons.append("工作区有未提交改动：数字说不清对应哪版代码")
    if not capabilities.get("pytest"):
        reasons.append(
            "沙箱里没有 pytest：自动验证对 Python 项目不生效，"
            "测到的是「没有修复循环」的智能体"
        )
    return reasons


def format_table(results: list[TaskResult]) -> str:
    """把逐任务结果渲染成对齐的文本表格，供 CLI 打印（纯格式化，无副作用）。"""
    lines = [
        f"{'任务':<34} {'档':<4} {'类别':<12} {'结果':<8} "
        f"{'工具调用':>8} {'步数':>5} {'验证':<10} {'修复':>4} {'重规划':>6} {'耗时':>8}",
        "-" * 118,
    ]
    for r in results:
        mark = {"passed": "通过", "failed": "未通过", "error": "无效"}[r.verdict]
        tier = {"basic": "基础", "deep": "进阶"}.get(r.tier, r.tier)
        lines.append(
            f"{r.task_id:<34} {tier:<4} {CATEGORY_LABELS.get(r.category, r.category):<12} "
            f"{mark:<8} {r.tool_calls:>8} {r.steps:>5} "
            f"{_verification_cell(r.verifications):<10} {r.repairs:>4} {r.replans:>6} "
            f"{r.agent_seconds:>7.1f}s"
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 判定能力自检
# --------------------------------------------------------------------------

# 一个已经正确的项目。判定在它上面**必须通过** —— 否则问题出在环境或判定命令，
# 而不是被测的智能体。
PREFLIGHT_TASK = EvalTask(
    id="_preflight",
    category=SINGLE_FILE,
    prompt="（自检任务，不会被交给智能体）",
    sources={"calc.py": "def add(a, b):\n    return a + b\n"},
    tests={
        "test_calc.py": (
            "import unittest\n"
            "\n"
            "from calc import add\n"
            "\n"
            "\n"
            "class AddTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(1, 2), 3)\n"
        )
    },
)


def preflight(sandbox: WslSandbox, fs: SandboxFs, base: str) -> None:
    """先证明「判定能通过」，再开始评测。

    这道检查来自一次真实事故：沙箱里没有 pytest，`python3 -m pytest` 于是对
    所有任务都返回失败，而**种子自检看到的是「20/20 未解决」** —— 一个看起来
    很干净、实际上什么都没测出来的结果。种子自检只能证明"没通过"，证明不了
    "有可能通过"；只有前置自检能。任何"判定永远不可能通过"的环境问题都在此拦下。
    """
    root = f"{base}/{PREFLIGHT_TASK.id}"
    clean_workspace(sandbox, root, base=base)
    materialize(PREFLIGHT_TASK, sandbox, fs, root)
    passed, detail, _ = judge(PREFLIGHT_TASK, sandbox, fs, root)
    if not passed:
        raise RuntimeError(
            "判定自检未通过：在一个已知正确的项目上，判定命令没能通过。\n"
            "此时任何评测结果都不可信 —— 先修好判定环境或判定命令。\n"
            f"判定命令：{PREFLIGHT_TASK.judge}\n"
            f"输出：\n{detail}"
        )


def sandbox_capabilities(sandbox: WslSandbox) -> dict[str, bool]:
    """沙箱里有哪些运行器。

    记进 baseline 是为了让数字可解释：**如果 `pytest` 是 false，那么智能体自己的
    自动验证（`detect_test_command` 需要它）在整个评测里从未生效过** ——
    这时测到的是"没有修复循环的智能体"。同一份通过率，含义完全不同。
    """
    probes = {
        "python3": "python3 -V",
        "pytest": "python3 -c 'import pytest'",
        "make": "command -v make",
        "node": "command -v node",
        "cargo": "command -v cargo",
        "go": "command -v go",
    }
    return {name: sandbox.run(command).ok for name, command in probes.items()}


def baseline_path(suite: str = "default") -> Path:
    """套件各自的 canonical 基线。

    分开存是有意的：长程档的通任务成本与波动量级都与前两档不同，
    混在一个文件里报会让人以为它们是可比的同一把尺子。
    """
    name = "baseline.json" if suite == "default" else f"baseline_{suite}.json"
    return Path(__file__).resolve().parent / name


def eval_audit_dir() -> Path:
    """评测运行的审计日志目录 —— **宿主侧**路径。

    `AuditLogger` 是宿主侧组件，别把沙箱路径交给它：`pathlib.Path("/home/hong/...")`
    在 Windows 上不是绝对路径（没有盘符），会被当成"当前盘符下的相对路径"，
    于是审计静默写到 `D:\\home\\hong\\...` 去。这正是本仓库文档里反复提醒的
    "宿主侧与沙箱侧是两处，别混淆"。
    """
    return Path(tempfile.gettempdir()) / "ubismart-eval-audit"


def _dirty_entries(porcelain: str, *, ignore: tuple[str, ...] = ()) -> list[str]:
    """从 `git status --porcelain` 的输出里挑出"算脏"的条目。

    **`ignore` 用仓库相对、posix 分隔的路径** —— 与 porcelain 输出同口径。
    这里踩过一次：拿**绝对 Windows 路径**去 `str.endswith` 匹配，而那行实际是
    `?? tests/eval/baseline_long.json`，永远匹配不上；偏偏测试夹具也照绝对路径
    构造，于是**测试通过而功能是坏的**。夹具必须与真实输出同格式。

    纯函数，便于直接测（否则只能在某棵树的具体状态上断言 —— 那种用例在干净的
    检出上会失败）。
    """
    skipped = {entry.replace("\\", "/").lstrip("/") for entry in ignore}
    kept: list[str] = []
    for line in porcelain.splitlines():
        if not line.strip():
            continue
        # 前两个字符是状态码，第三格是空格；重命名形如 `R  old -> new`
        path = line[3:].strip().strip('"')
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if path.replace("\\", "/").lstrip("/") in skipped:
            continue
        kept.append(line)
    return kept


def _repo_relative(paths: tuple[str, ...]) -> tuple[str, ...]:
    """把（可能是绝对的）路径换算成仓库相对、posix 分隔的形式。"""
    root = Path(__file__).resolve().parents[2]
    relatives: list[str] = []
    for raw in paths:
        candidate = Path(raw)
        try:
            resolved = (
                candidate.resolve()
                if candidate.is_absolute()
                else (root / candidate).resolve()
            )
            relatives.append(resolved.relative_to(root).as_posix())
        except (OSError, ValueError):
            relatives.append(str(raw).replace("\\", "/"))
    return tuple(relatives)


def baseline_files() -> tuple[str, ...]:
    """`tests/eval/baseline*.json` 的仓库相对 posix 路径。

    它们是**产物**，不是测量的输入 —— 任何关于"工作树干不干净"的判断都该把它们
    排除。这里踩过一次：`_run_all` 里的时间戳调用拿不到目标路径（它不知道跑的是
    哪个套件），于是刚写出来的 `baseline_long.json` 被当成了脏改动，一份在干净
    树上测出来的基线被记成 `git_dirty: true` —— 保守方向的错，但会让人误以为
    那份数字不可用。
    """
    directory = Path(__file__).resolve().parent
    root = directory.parents[1]
    return tuple(
        sorted(path.relative_to(root).as_posix() for path in directory.glob("baseline*.json"))
    )


def git_state(*, ignore: tuple[str, ...] = ()) -> dict[str, object]:
    """baseline 对应的代码版本。

    一份说不清对应哪版代码的通过率没有意义：下一版涨了 10 个点，是因为改了能力，
    还是因为跑的时候工作区里躺着别的改动？`git_dirty` 就是把这件事写明白 ——
    只在干净工作区上跑出来的数字才可比较。

    `ignore` 用来排除**本次要写入的 baseline 文件自己**。少了它会有个很别扭的
    死结：第一次写 baseline 会把树弄脏，于是"再测另一个套件"永远被拒 ——
    而那个文件是本次测量的**产物**，不是测量的输入。踩过一次，白跑一轮。
    """
    root = Path(__file__).resolve().parents[2]

    def _git(*args: str) -> str:
        """在仓库根执行一条 git 命令，出错时返回空串。"""
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return proc.stdout.strip()

    changed = _dirty_entries(
        _git("status", "--porcelain"),
        # 显式目标（`--baseline <任意路径>` 时用得上）+ 全部基线产物
        ignore=(*_repo_relative(ignore), *baseline_files()),
    )
    return {
        "git_commit": _git("rev-parse", "--short", "HEAD"),
        "git_dirty": bool(changed),
    }
