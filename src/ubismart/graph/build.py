"""组装 LangGraph。

拓扑：

    START → planner → act → steering_cancel
              ┌─(有 tool_calls)─→ approval_gate → tools ─→ steering_cancel
              └─(无 tool_calls)─→ verify ─┬─(通过)─→ review ─┬─(通过)─→ advance → replan
                                          │                 ├─→ act
                                          │                 └─→ respond → END
                                       │                 └─(阻断)─┐
                                       └─(失败)────────────────────┴─┬─(有预算)→ repair → act
                                                                     └─(用尽)──→ replan

act ⇄ tools 是执行内核，approval_gate 做审批。**两道质量关**：verify 在一步做完后
跑测试/构建（行为对不对），review 在验证通过后做确定性代码审查（干不干净）——
测试全绿也可以是坏的代码：调试残留、被改弱的断言、语法坏掉的分支。
任一关没过都进 repair 重试 —— 这就是「失败驱动的修复循环」。

planner 开局分解，**replan 在每次步进后重新审视剩余步骤** —— 计划可以在执行中
被修正（补一步、砍掉已经没必要的一步），否则就是跟着过时计划走到黑。
「修不了就改计划」是自主性的另一半：repair 修的是**这一步**，replan 修的是**后面**。

advance 步进，respond 收尾。

收尾前还有 `ensure_write`：计划含 implement、但整轮没有通过文件工具改过源码时，
补一个明确的实现步回到 act；只补一次，避免只读计划直接进入 respond。
"""

from __future__ import annotations

import math
import posixpath
import re
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from ubismart.agents.explore import make_explore_runner, make_review_runner
from ubismart.config import (
    PRODUCTION_PROFILES,
    Settings,
    apply_security_profile,
    get_settings,
)
from ubismart.graph.nodes import (
    advance,
    ensure_write,
    make_act_node,
    make_approval_gate_node,
    make_planner_node,
    make_replan_node,
    make_respond_node,
    make_review_node,
    make_steering_cancel_node,
    make_steering_final_node,
    make_steering_step_node,
    make_tools_node,
    make_verify_node,
    nudge,
    repair,
)
from ubismart.graph.nodes.orchestrator_fix import prepare_orchestrator_fix
from ubismart.graph.routing import (
    ACT,
    ADVANCE,
    APPROVE,
    ENSURE_WRITE,
    NUDGE,
    ORCHESTRATOR_FIX,
    PLAN_PREVIEW,
    REPAIR,
    REPLAN,
    RESPOND,
    REVIEW,
    STEERING_CANCEL,
    STEERING_FINAL,
    STEERING_STEP,
    TOOLS,
    VERIFY,
    make_route_after_review,
    make_route_after_steering_final,
    make_route_after_verify,
    route_after_planner,
    route_after_replan,
    route_after_steering_cancel,
    route_after_steering_step,
    route_after_synthesize,
)
from ubismart.graph.state import AgentState
from ubismart.identity.access import ACCESS_READ_ONLY
from ubismart.knowledge.store import KnowledgeStore
from ubismart.llm.context import context_budget_for
from ubismart.llm.deepseek import build_llm
from ubismart.memory.longterm import (
    resolve_global_memory_root,
    resolve_memory_root,
)
from ubismart.orchestrator import make_worker_runner, route_entry
from ubismart.orchestrator.document_workers import (
    make_author_runner,
    make_document_runner,
    make_report_review_runner,
    make_vision_runner,
)
from ubismart.orchestrator.implement import make_implement_runner
from ubismart.orchestrator.patch_review import make_patch_reviewer
from ubismart.orchestrator.subgraph import build_orchestrator_subgraph
from ubismart.platform.concurrency import ConcurrencyGovernor
from ubismart.platform.read_cache import ReadCache
from ubismart.sandbox.backend import build_sandbox
from ubismart.sandbox.fs import SandboxFs
from ubismart.sandbox.policy import SessionPolicy, parse_allow_rules
from ubismart.sandbox.wsl_exec import resolve_workspace
from ubismart.security.lab_network import lab_network_from_settings
from ubismart.session.steering import SteeringController
from ubismart.session.tool_journal import ToolJournal
from ubismart.tools.delegate import EXPLORE_TOOL_NAMES, build_delegate_tool
from ubismart.tools.documents import DOCUMENT_READ, PDF_PAGE_IMAGE
from ubismart.tools.files import (
    EDIT_TOOL_NAME,
    LIST_TOOL_NAME,
    READ_TOOL_NAME,
    WRITE_TOOL_NAME,
)
from ubismart.tools.knowledge import KNOWLEDGE_READ, KNOWLEDGE_SEARCH
from ubismart.tools.registry import build_tools
from ubismart.tools.report import REPORT_CHECK, REPORT_EXPORT, REPORT_READ
from ubismart.tools.search import FIND_FILES
from ubismart.tools.vision import IMAGE_INSPECT
from ubismart.workspace.citation import make_citation_validator

# planner + respond 各算 1 次，再留少量余量给中断/重入
_RECURSION_MARGIN = 10


def _aux_model(
    settings: Any,
    fallback: Any,
    model: str,
    *,
    model_override: str = "",
    provider_name: str = "",
    governor: Any = None,
    secret_store: Any = None,
    capabilities: tuple[str, ...] = ("chat",),
) -> Any:
    """按需构造一个非流式辅助模型；空串/与主模型相同则复用 `fallback`。

    planner / answer judge / patch review 只需要 chat + JSON；单步问答还要
    绑定工具，传 `capabilities=("tools", "chat")`。用独立模型可以把简单任务
    挡在 thinking 模型之外。会话显式选模型时（`model_override` 非空）一律
    以会话为准，不再拆辅助模型。
    """
    if model_override or not model or model == settings.deepseek_model:
        return fallback
    return build_llm(
        settings,
        streaming=False,
        model_override=model,
        provider_name=provider_name,
        task_type="agent",
        required_capabilities=capabilities,
        governor=governor,
        secret_store=secret_store,
    )


def estimate_recursion_limit(
    max_plan_steps: int,
    max_tool_rounds: int,
    max_repair_rounds: int,
    max_replans: int,
    *,
    orchestrator_enabled: bool = False,
    orchestrator_max_tasks: int = 6,
    orchestrator_checkpoint_every: int = 4,
    orchestrator_fix_rounds: int = 0,
    orchestrator_task_retries: int = 0,
    orchestrator_document_checkpoint: bool = False,
) -> int:
    """按图拓扑估算 `recursion_limit`，避免把限额算小导致正常任务误报。

    一个周期（act 跑满本轮工具预算、直到不再产 tool_calls）最坏走过的超步：
    `act` 被调 (轮次+1) 次（末次超预算不产 tool_calls，直接去 verify）
    + `steering_cancel` 每次 act 后 1 次、每次 tools 后 1 次（共 `2×轮次+1`）
    + `approval_gate` 与 `tools` 各 轮次 次 + `verify` 1 次 + `review` 1 次，
    即 `5×轮次 + 4`。

    这个公式已经**算歪过三次**，每次都是漏算了某个会「重新开始」的机制：

    1. `repair` 把工具轮次清零（见 nodes/repair.py），所以每一轮修复都重新吃满
       一个完整周期 —— 一步最多 (修复次数+1) 个周期。
    2. `replan` 在修复用尽后还能给新做法**重置修复预算与轮次**，所以「周期 × 修复」
       这一整块会再重复 (重规划次数+1) 遍。
    3. `replan` 的**两个入口各有一个额度**（见 nodes/replan.py），所以一步做完后
       除了失败重规划，还可能再走一次「步进微调」，两者会叠加。
    4. `ensure_write` 在计划耗尽、整轮零文件工具改动时还会补**一个** implement
       步（见 nodes/ensure_write.py），因此最多比 `max_plan_steps` 多一步。

    漏算任何一项，走了那条路径的任务都会撞上 GraphRecursionError，
    而拿不到「试过但没修好」的收尾。

    **新增会让计数器归零的节点时，必须回来同步这个函数。**

    关于 `review`：它每周期恰 1 次，且与 verify **共用** `retry` 修复预算
    （review 阻断走的还是同一条 REPAIR 边），所以阶段结构不变，只是每周期多 1 个
    超步。若哪天给 review 单开一个修复计数器，这里要多乘一层 `(审查修复次数+1)`。
    """
    per_cycle = (
        (max_tool_rounds + 1)          # act
        + (2 * max_tool_rounds + 1)    # steering_cancel（act 后与 tools 后）
        + 2 * max_tool_rounds          # approval_gate + tools
        + 2                            # verify + review
    )
    phase = (max_repair_rounds + 1) * per_cycle + max_repair_rounds
    # 最坏路径是「一路失败」：每个阶段（修复用尽）之后都进一次 replan，
    # **包括最后一个**——它负责放弃并把剩余步骤砍掉。所以是 (重规划次数+1) 个
    # 「阶段 + replan」。
    per_step = (max_replans + 1) * (phase + 1)
    # 一步若**一个改动都没产生**，会经 nudge 重做一轮（上限一次，见 nodes/nudge.py）：
    # nudge 节点 1 个超步 + 一个完整的执行周期。
    per_step += per_cycle + 1
    # Phase 3D：advance 之后多一个 steering_step 消费点。
    per_step += 1
    # 失败重规划若让本步通过，仍会走 advance → steering_step → replan
    # （步进微调），这两个超步落在相邻步骤之间，最多每步各一次。
    # ensure_write 在计划耗尽后还会补一个 implement 步（上限一次），
    # 这一步仍可能走完整的 act/verify/review/replan 周期。
    base = (max_plan_steps + 1) * (per_step + 2) + 1 + _RECURSION_MARGIN
    if not orchestrator_enabled:
        return base
    # 独立子图：survey + select_workflow + plan_tasks + steering_plan +
    # write_gate/fan_in，以及每个 checkpoint 边界的 scheduler + steering_dispatch。
    # 边界数由完成数决定；动态扩展上限就是 max_tasks。
    # 用户重规划会让任务重新规划，所以整块按 (max_replans + 1) 再重复。
    max_tasks = max(int(orchestrator_max_tasks), 1)
    checkpoint_every = max(int(orchestrator_checkpoint_every), 1)
    retries = max(int(orchestrator_task_retries), 0)
    # 重试会让同一个 task_id 再次完成，边界数按总完成数而不是任务数算。
    completions = max_tasks * (retries + 1)
    checkpoint_boundaries = math.ceil(completions / checkpoint_every)
    # document 任务每个完成点都强制形成一次边界（is_document_boundary），
    # 不受 checkpoint_every 合并；最坏情况是全部任务都是 document。
    document_boundaries = (
        completions if orchestrator_document_checkpoint else 0
    )
    boundaries = max(1, checkpoint_boundaries, document_boundaries)
    orchestrator_extra = (max_replans + 1) * (6 + boundaries * 2)
    # RFC-0008：每次修复轮都会重入 orchestrator，然后回到 verify →
    # review/repair/replan。按"一个完整阶段 + 一个编排块"计。
    fix_rounds = max(int(orchestrator_fix_rounds), 0)
    orchestrator_extra += fix_rounds * (
        (6 + boundaries * 2) + per_step + 2
    )
    # 父图里的 orchestrator 节点本身 + 子图入口/出口各一个超步。
    orchestrator_extra += 2
    return base + orchestrator_extra


def _plan_preview_node(_state: AgentState) -> dict[str, str]:
    """计划预览的收尾节点：不执行 act，只把本轮标记为正常结束。"""
    return {"run_status": "finished"}


def build_graph(
    settings: Settings | None = None,
    *,
    checkpointer=None,
    allow_write: bool = False,
    policy: SessionPolicy | None = None,
    sandbox: Any | None = None,
    library_sandbox: Any | None = None,
    steering: SteeringController | None = None,
    governor: ConcurrencyGovernor | None = None,
    model_override: str = "",
    provider_name: str = "",
    secret_store: Any | None = None,
    file_access: Any | None = None,
    host_mode: bool = False,
    host_fs: Any | None = None,
    host_snapshots: Any | None = None,
    host_exec: Any | None = None,
    rich_text: bool = False,
):
    """组装并编译主图（direct 快速路径 + 编排子图）。

    先把协作依赖建好再接线：安全 profile 生效后确定 `allow_write`，只解析一次
    工作区根并回写沙箱（避免 verify 自行推导退回 $HOME），把仓库外记忆目录加入
    可写绑定，再构建工具、LLM 与各路 worker runner，最后按拓扑加节点与条件边并
    `compile`。

    参数：
        settings：配置；缺省读全局 `get_settings()`，套用安全 profile（生产档
            会强制关闭 `allow_write`，fail closed）。
        checkpointer：LangGraph checkpoint 存储；缺省用内存 `MemorySaver`。
        allow_write：是否允许写；生产 profile 下会被覆盖为 False。
        policy：审批策略；缺省按 settings 与 allow_write 构造 `SessionPolicy`。
        sandbox：唯一沙箱实例，缺省按 governor 的 WSL 槽位构建。环境探测结果
            缓存在实例上，调用方应复用同一份，避免重复冷启动探测。
        library_sandbox：资料库专用沙箱（固定在 WSL，与 host 执行代理隔离）。
        steering：steering 控制器；缺省建空队列，供测试/脚本直接调用。
        governor：并发治理器；缺省按 settings 新建。
        model_override / provider_name：会话级模型覆盖与 provider 选择。
        secret_store：密钥提供者。
        file_access / host_fs / host_snapshots / host_exec：host 工作区执行后端。
        host_mode：是否处于 host 工作区模式。
        rich_text：是否启用富文本渲染（透传给 act/respond）。

    返回：
        已 `compile` 的图对象。节点只读状态、返回增量；事件与审计由 runtime 写，
        节点本身不产事件。

    副作用：会改写 `sandbox.settings`（补 `wsl_workspace`）、在沙箱内创建记忆目录
    并追加可写绑定 —— 这些属于运行时装配，不是图逻辑。
    """
    # 一次运行只该有一份沙箱：环境探测（$HOME、bwrap、rg）的结果缓存在**实例**上，
    # 各建一份就等于各探一遍 —— 曾经这里是 runtime / build_tools / verify 三份，
    # 冷启动光探测就要 4 次 wsl.exe 进程启动。
    settings = apply_security_profile(settings or get_settings())
    if str(settings.security_profile or "").strip().lower() in PRODUCTION_PROFILES:
        allow_write = False
    policy = policy or SessionPolicy(
        allow_write=allow_write,
        approval_mode=settings.approval_mode,
        allow_rules=parse_allow_rules(settings.allow_rules),
        read_deny_globs=settings.read_deny_globs,
        security_profile=settings.security_profile,
        lab_network=lab_network_from_settings(settings),
    )
    governor = governor or ConcurrencyGovernor(settings)
    sandbox = sandbox or build_sandbox(settings, slots=governor.wsl)
    # runtime 会把自己的 controller 传进来；直接 build_graph 的调用方
    # （测试、脚本）拿一个空队列即可。
    steering = steering or SteeringController()
    # 工作区只解析一次，再往下传：verify 的沙箱是共享的，它那份 settings 未必带
    # `--workspace` 覆盖，让它自己推会退回 $HOME。
    root = resolve_workspace(settings, sandbox)
    # bwrap 的 workdir/可写绑定读的是 sandbox.settings；配置留空时把推导值写回。
    if sandbox.settings.wsl_workspace != root:
        sandbox.settings = settings.model_copy(update={"wsl_workspace": root})
    # 不可信仓库的记忆在仓库外；bwrap 只绑定工作区，必须显式加入可写绑定。
    memory_root = resolve_memory_root(settings, sandbox, root)
    global_memory_root = resolve_global_memory_root(settings, sandbox)
    for path in [memory_root, global_memory_root]:
        if path and path != root:
            sandbox.ensure_directory(path)
            sandbox.add_extra_bind(path)
    # 同一次运行内只读 worker 共享内容缓存；写路径会主动失效。
    read_cache = ReadCache(settings.read_cache_max_bytes)
    tools = build_tools(
        settings,
        allow_write=allow_write,
        allow_execution=policy.access_mode != ACCESS_READ_ONLY,
        sandbox=sandbox,
        # 资料库固定在 WSL；host 工作区的执行代理不能用来读它。
        library_sandbox=library_sandbox,
        read_cache=read_cache,
        file_access=file_access,
        host_mode=host_mode,
        host_fs=host_fs,
        host_snapshots=host_snapshots,
        host_root="",
        host_exec=host_exec,
    )
    # 有副作用工具的执行日志放在宿主审计目录，不依赖沙箱。
    journal = ToolJournal(
        Path(settings.resolved_audit_dir) / "tool_journal.jsonl",
        enabled=settings.tool_journal_enabled,
    )

    # 不绑定工具的实例留给 planner / respond，避免它们在规划或收尾阶段发起动作
    llm = build_llm(
        settings,
        streaming=True,
        model_override=model_override,
        provider_name=provider_name,
        task_type="agent",
        required_capabilities=("tools", "chat"),
        governor=governor,
        secret_store=secret_store,
    )
    # 问答收尾专用模型。会话显式选了模型时以会话为准；与主模型相同时复用 llm。
    answer_llm = None
    if (
        not model_override
        and settings.answer_model
        and settings.answer_model != settings.deepseek_model
    ):
        answer_llm = build_llm(
            settings,
            streaming=True,
            model_override=settings.answer_model,
            provider_name=provider_name,
            task_type="agent",
            required_capabilities=("chat",),
            governor=governor,
            secret_store=secret_store,
        )
    # planner 与 answer judge 只需要 chat + JSON；独立配置可把简单请求挡在
    # thinking 模型之外。空串/与主模型相同则复用主模型。
    planner_llm = _aux_model(
        settings,
        llm,
        settings.planner_model,
        model_override=model_override,
        provider_name=provider_name,
        governor=governor,
        secret_store=secret_store,
    )
    answer_judge_llm = (
        _aux_model(
            settings,
            llm,
            settings.answer_judge_model,
            model_override=model_override,
            provider_name=provider_name,
            governor=governor,
            secret_store=secret_store,
        )
        if settings.answer_judge_model
        else None
    )
    qa_llm = _aux_model(
        settings,
        llm,
        settings.qa_model,
        model_override=model_override,
        provider_name=provider_name,
        governor=governor,
        secret_store=secret_store,
        capabilities=("tools", "chat"),
    )
    # 模型分层：explore/review/implement worker 可独立使用更便宜的模型；
    # 空串表示沿用主模型。
    worker_llm = llm
    if settings.orchestrator_worker_model:
            worker_llm = build_llm(
                settings,
                streaming=True,
                model_override=settings.orchestrator_worker_model,
                provider_name=provider_name,
                task_type="worker",
                governor=governor,
                secret_store=secret_store,
            )
    # 工作流选择/任务图生成只需要 chat + JSON 模式，可以用更便宜的模型。
    planning_llm = llm
    if settings.orchestrator_planner_model:
        planning_llm = build_llm(
            settings,
            streaming=False,
            model_override=settings.orchestrator_planner_model,
            provider_name=provider_name,
            task_type="agent",
            required_capabilities=("chat",),
            governor=governor,
            secret_store=secret_store,
        )

    def _role_llm(model: str) -> Any:
        """角色级模型覆盖；未配置时沿用 worker_llm（再退到主模型）。"""
        if not model or model == settings.orchestrator_worker_model:
            return worker_llm
        return build_llm(
            settings,
            streaming=True,
            model_override=model,
            provider_name=provider_name,
            task_type="worker",
            governor=governor,
            secret_store=secret_store,
        )

    explore_llm = _role_llm(settings.orchestrator_explore_model)
    review_llm = _role_llm(settings.orchestrator_review_model)
    implement_llm = _role_llm(settings.orchestrator_implement_model)
    # 补丁审查只读 diff，可独立用更便宜/非 thinking 的模型；空串沿用 review。
    patch_review_llm = _aux_model(
        settings,
        review_llm,
        settings.patch_review_model,
        model_override=model_override,
        provider_name=provider_name,
        governor=governor,
        secret_store=secret_store,
    )
    document_llm = _role_llm(settings.orchestrator_document_model)
    author_llm = _role_llm(settings.orchestrator_author_model)

    # 子智能体/编排 worker 共用同一份只读 Explore runner。
    # delegate 工具只在 explore_enabled 时绑定；orchestrator 只使用 runner。
    explore_runner = None
    review_runner = None
    delegate_runner = None
    citation_validator = None
    explore_tools: list[Any] = []
    if settings.explore_enabled or settings.orchestrator_enabled:
        workspace_fs = SandboxFs(sandbox, root)
        # 引用校验不只看路径存在：行号必须在文件范围内、不能指向空行，
        # 且 note 里的关键符号应能在文件中找到（见 workspace/citation.py）。
        citation_validator = make_citation_validator(workspace_fs)
        explore_tools = [tool for tool in tools if tool.name in EXPLORE_TOOL_NAMES]
        explore_runner = make_explore_runner(
            llm=explore_llm,
            tools=explore_tools,
            settings=settings,
            citation_validator=citation_validator,
        )
    if settings.orchestrator_enabled:
        review_runner = make_review_runner(
            llm=review_llm,
            tools=explore_tools,
            settings=settings,
            citation_validator=citation_validator,
        )
    # cheaper-first：首次用角色模型，重试时升级到主模型。
    explore_fallback_runner = None
    review_fallback_runner = None
    if explore_runner is not None and settings.orchestrator_explore_model:
        explore_fallback_runner = make_explore_runner(
            llm=llm,
            tools=explore_tools,
            settings=settings,
            citation_validator=citation_validator,
        )
    if review_runner is not None and settings.orchestrator_review_model:
        review_fallback_runner = make_review_runner(
            llm=llm,
            tools=explore_tools,
            settings=settings,
            citation_validator=citation_validator,
        )
    implement_runner = None
    implement_fallback_runner = None
    if settings.orchestrator_enabled and settings.orchestrator_write_enabled and allow_write:
        implement_runner = make_implement_runner(
            llm=implement_llm, sandbox=sandbox, root=root, settings=settings
        )
        # 首轮高风险 implement 也要能升级到主模型；fallback 复用同一个 llm
        # 对象，不会多建客户端。
        implement_fallback_runner = make_implement_runner(
            llm=llm, sandbox=sandbox, root=root, settings=settings
        )
    patch_reviewer = (
        make_patch_reviewer(patch_review_llm, settings)
        if (
            settings.orchestrator_enabled
            and settings.orchestrator_patch_review
        )
        else None
    )
    document_runner = None
    vision_runner = None
    author_runner = None
    report_review_runner = None
    if settings.orchestrator_enabled:
        document_tools = [
            tool
            for tool in tools
            if tool.name in {
                DOCUMENT_READ,
                PDF_PAGE_IMAGE,
                LIST_TOOL_NAME,
                FIND_FILES,
            }
        ]
        vision_tools = [
            tool for tool in tools if tool.name == IMAGE_INSPECT
        ]
        image_tool = vision_tools[0] if vision_tools else None
        report_tools = [
            tool
            for tool in tools
            if tool.name in {
                REPORT_EXPORT,
                REPORT_CHECK,
                REPORT_READ,
                READ_TOOL_NAME,
                WRITE_TOOL_NAME,
                EDIT_TOOL_NAME,
                KNOWLEDGE_READ,
                KNOWLEDGE_SEARCH,
            }
        ]
        knowledge_store = (
            KnowledgeStore(sandbox, root)
            if (
                settings.deep_workflows_enabled
                and settings.knowledge_artifacts_enabled
            )
            else None
        )
        document_runner = make_document_runner(
            llm=document_llm,
            tools=document_tools,
            knowledge_store=knowledge_store,
            settings=settings,
            image_tool=image_tool,
        )
        vision_runner = make_vision_runner(tools=vision_tools)
        author_runner = make_author_runner(
            llm=author_llm,
            tools=report_tools,
            settings=settings,
            knowledge_store=knowledge_store,
        )
        report_review_runner = make_report_review_runner(
            tools=report_tools,
            llm=review_llm,
            settings=settings,
        )
    if settings.explore_enabled:
        delegate_runner = explore_runner
        tools = [*tools, build_delegate_tool()]

    llm_with_tools = llm.bind_tools(tools)
    # 单步问答专用模型同样绑定工具：问答步骤也可能需要一次 file_read 取证。
    qa_llm_with_tools = (
        qa_llm.bind_tools(tools) if qa_llm is not llm else None
    )
    # 被 nudge 的实现步强制出一次工具动作；provider 不支持时 act 会回退。
    llm_forced = llm.bind_tools(tools, tool_choice="required")

    graph = StateGraph(AgentState)
    graph.add_node(
        "planner",
        make_planner_node(
            planner_llm,
            max_steps=settings.max_plan_steps,
            allow_write=allow_write,
            delegate_enabled=settings.explore_enabled,
            retry_attempts=settings.retry_attempts,
            retry_base_delay=settings.retry_base_delay_s,
            retry_max_delay=settings.retry_max_delay_s,
            retry_max_total_wait=settings.retry_max_total_wait_s,
            context_budget=context_budget_for(settings, "planner"),
        ),
    )
    graph.add_node(PLAN_PREVIEW, _plan_preview_node)
    graph.add_node(
        "act",
        make_act_node(
            llm_with_tools,
            qa_llm=qa_llm_with_tools,
            max_tool_rounds=settings.max_tool_rounds,
            allow_write=allow_write,
            max_repair_rounds=settings.max_repair_rounds,
            budget=context_budget_for(settings, "act"),
            delegate_enabled=settings.explore_enabled,
            forced_llm=llm_forced,
            rich_text=rich_text,
            retry_attempts=settings.retry_attempts,
            retry_base_delay=settings.retry_base_delay_s,
            retry_max_delay=settings.retry_max_delay_s,
            retry_max_total_wait=settings.retry_max_total_wait_s,
        ),
    )
    graph.add_node(APPROVE, make_approval_gate_node(policy))
    tool_artifact_fs = SandboxFs(sandbox, root)

    def _write_tool_artifact(
        thread_id: str, call_id: str, text: str
    ) -> str:
        """把一条超长工具结果落盘到工作区，返回相对路径。

        落点固定为 `.agent/artifacts/tool-results/<thread>/<call>.txt`；
        thread/call 会清洗成安全文件名并截断，避免路径穿越或超长文件名。
        """
        safe_thread = re.sub(
            r"[^A-Za-z0-9_.-]", "_", thread_id or "run"
        )[:60]
        safe_call = re.sub(
            r"[^A-Za-z0-9_.-]", "_", call_id or "call"
        )[:60]
        rel = posixpath.join(
            ".agent",
            "artifacts",
            "tool-results",
            safe_thread,
            f"{safe_call}.txt",
        )
        tool_artifact_fs.write_text(posixpath.join(root, rel), text)
        return rel

    graph.add_node(
        TOOLS,
        make_tools_node(
            tools,
            delegate_runner=delegate_runner,
            max_delegate_calls=settings.max_delegate_calls,
            max_concurrent_agents=settings.max_concurrent_agents,
            max_concurrent_tools=settings.max_concurrent_tools,
            journal=journal,
            governor=governor,
            sandbox=sandbox,
            allow_write=allow_write,
            artifact_writer=_write_tool_artifact,
        ),
    )
    graph.add_node(VERIFY, make_verify_node(sandbox, root))
    graph.add_node(REVIEW, make_review_node(sandbox, root))
    graph.add_node(NUDGE, nudge)
    graph.add_node(REPAIR, repair)
    graph.add_node(ORCHESTRATOR_FIX, prepare_orchestrator_fix)
    graph.add_node("advance", advance)
    graph.add_node(
        REPLAN,
        make_replan_node(
            planner_llm,
            max_replans=settings.max_replans,
            max_plan_steps=settings.max_plan_steps,
        ),
    )
    graph.add_node(
        "respond",
        make_respond_node(
            llm,
            answer_llm=answer_llm,
            answer_judge_llm=answer_judge_llm,
            max_repair_rounds=settings.max_repair_rounds,
            budget=context_budget_for(settings, "respond"),
            rich_text=rich_text,
            verify_enabled=settings.verify_enabled,
            retry_attempts=settings.retry_attempts,
            retry_base_delay=settings.retry_base_delay_s,
            retry_max_delay=settings.retry_max_delay_s,
            retry_max_total_wait=settings.retry_max_total_wait_s,
            strict_grounding=settings.answer_strict_grounding,
            answer_judge_enabled=settings.answer_judge_enabled,
            answer_judge_max_evidence_chars=(
                settings.answer_judge_max_evidence_chars
            ),
            answer_judge_min_score=settings.answer_judge_min_score,
        ),
    )

    # ---- Phase 3A orchestrator ----
    worker_runner = make_worker_runner(
        explore_runner=explore_runner,
        review_runner=review_runner,
        implement_runner=implement_runner,
        explore_fallback_runner=explore_fallback_runner,
        review_fallback_runner=review_fallback_runner,
        implement_fallback_runner=implement_fallback_runner,
        document_runner=document_runner,
        vision_runner=vision_runner,
        author_runner=author_runner,
        report_review_runner=report_review_runner,
        sandbox=sandbox,
        root=root,
        memory_top_k=settings.memory_top_k,
        settings=settings,
    )
    # 独立子图：父图只看到 orchestrator 一个节点；内层节点通过
    # `subgraphs=True` 的 stream 上报事件。
    graph.add_node(
        "orchestrator",
        build_orchestrator_subgraph(
            llm=llm,
            settings=settings,
            sandbox=sandbox,
            root=root,
            worker_runner=worker_runner,
            steering=steering,
            allow_write=allow_write,
            governor=governor,
            planning_llm=planning_llm,
            patch_reviewer=patch_reviewer,
        ),
    )
    graph.add_edge(ORCHESTRATOR_FIX, "orchestrator")
    graph.add_node(STEERING_STEP, make_steering_step_node(steering, settings))
    graph.add_node(
        STEERING_CANCEL, make_steering_cancel_node(steering, settings)
    )
    graph.add_node(STEERING_FINAL, make_steering_final_node(steering, settings))
    graph.add_node(ENSURE_WRITE, ensure_write)

    # direct 走单 agent；orchestrated 进独立子图，最后仍回到 planner。
    graph.add_conditional_edges(
        START,
        route_entry,
        {"planner": "planner", "survey": "orchestrator"},
    )
    graph.add_conditional_edges(
        "orchestrator",
        route_after_synthesize,
        {
            STEERING_FINAL: STEERING_FINAL,
            "planner": "planner",
            VERIFY: VERIFY,
        },
    )
    graph.add_conditional_edges(
        "planner",
        route_after_planner,
        {ACT: "act", PLAN_PREVIEW: PLAN_PREVIEW},
    )
    graph.add_edge(PLAN_PREVIEW, END)
    # act ⇄ tools 的每一段都先过取消检查点：cancel 不必等整个 step 跑完，
    # 且在真正执行工具之前就能截断。add/replan/pause 不在这里消费。
    graph.add_edge("act", STEERING_CANCEL)
    graph.add_edge(TOOLS, STEERING_CANCEL)
    graph.add_conditional_edges(
        STEERING_CANCEL,
        route_after_steering_cancel,
        {
            STEERING_FINAL: STEERING_FINAL,
            APPROVE: APPROVE,
            VERIFY: VERIFY,
            ACT: "act",
        },
    )
    graph.add_edge(APPROVE, TOOLS)
    graph.add_conditional_edges(
        VERIFY,
        make_route_after_verify(
            settings.max_repair_rounds,
            max_same_failures=settings.max_same_failures,
            max_orchestrator_fix_rounds=settings.orchestrator_fix_rounds,
        ),
        {
            ORCHESTRATOR_FIX: ORCHESTRATOR_FIX,
            REPAIR: REPAIR,
            REPLAN: REPLAN,
            REVIEW: REVIEW,
            RESPOND: STEERING_FINAL,
        },
    )
    # 验证通过后过一遍代码审查，它决定是步进还是打回修复
    graph.add_conditional_edges(
        REVIEW,
        make_route_after_review(
            settings.max_repair_rounds,
            nudge_empty_steps=settings.nudge_empty_steps,
            max_same_failures=settings.max_same_failures,
        ),
        {
            NUDGE: NUDGE,
            REPAIR: REPAIR,
            REPLAN: REPLAN,
            ADVANCE: ADVANCE,
            RESPOND: STEERING_FINAL,
        },
    )
    # 一步没产生任何改动 → 带提示重做一次（上限一次，见 nodes/nudge.py）
    graph.add_edge(NUDGE, "act")
    graph.add_edge(REPAIR, "act")
    # 步进之后先消费干预，再由 replan 重写剩余步骤（甚至清空，直接去收尾）。
    graph.add_edge(ADVANCE, STEERING_STEP)
    graph.add_conditional_edges(
        STEERING_STEP,
        route_after_steering_step,
        {REPLAN: REPLAN, RESPOND: RESPOND},
    )
    graph.add_conditional_edges(
        REPLAN,
        route_after_replan,
        {ACT: ACT, RESPOND: STEERING_FINAL},
    )
    # 所有进入 respond 的路径都先经过 final 消费点：单步任务也能被取消。
    # 收尾前再做一次确定性的零写入检查：计划含 implement 但整轮没有文件工具
    # 改动时，补一个实现步给 act，而不是让 respond 直接接受“诊断完”。
    graph.add_conditional_edges(
        STEERING_FINAL,
        make_route_after_steering_final(allow_write=allow_write),
        {ENSURE_WRITE: ENSURE_WRITE, RESPOND: RESPOND},
    )
    graph.add_edge(ENSURE_WRITE, ACT)
    graph.add_edge(RESPOND, END)

    return graph.compile(checkpointer=checkpointer or MemorySaver())
