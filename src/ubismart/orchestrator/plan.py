"""orchestrator 的规划节点：把用户请求拆成可调度的任务图并做确定性兜底。

`make_plan_tasks_node` 返回的节点按序完成：

1. 读仓库画像/变更契约，决定 write/document/fix/replan 模式与写波次窗口；
2. 调规划 LLM，或复用 `select_workflow` 预取的任务图（`_acquire_tasks`）；
3. 宿主校验：`_salvage_task_graph` 做无歧义修正，`validate_tasks` 做结构
   校验；失败先让模型带着错误修复一次（`_repair_degraded_plan`），仍失败
   才确定性降级（单 implement / 文档兜底），并显式标记 degraded；
4. S2 归一化 `TaskContract`、S4 独立评审、S5 预估卡（评审与预估并行）；
5. 输出窄状态：tasks/status/contract/评审/预估/plan_version 等。

不变量：`unknown` 非空的契约不会进入 scheduler；`plan_version` 每次递增
让旧审批卡失效；模型产出的预算字段不可信，需在派发时夹紧。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig

from ubismart.config import Settings
from ubismart.graph.state import AgentState
from ubismart.knowledge.architecture import apply_change_contract
from ubismart.llm.deepseek import with_json_output
from ubismart.orchestrator.contracts import TaskGraph
from ubismart.orchestrator.estimator import (
    Estimator,
    role_models_from_settings,
)
from ubismart.orchestrator.graph import validate_tasks
from ubismart.orchestrator.parallelism import (
    dedupe_readonly_tasks,
    parallel_stats,
)
from ubismart.orchestrator.plan_review import (
    PlanReview,
    normalize_contract,
    review_plan,
    validate_nested_plan,
)
from ubismart.orchestrator.state import request_of
from ubismart.orchestrator.survey import compact_repo_summary
from ubismart.platform.blocking import run_blocking
from ubismart.session.recovery import retry_async


def _default_write_task(
    request: str, summary: dict[str, Any]
) -> dict[str, Any] | None:
    """写模式下的保守兜底：单个 implement，覆盖源码顶层目录。"""
    dirs = [
        str(item).strip().strip("/")
        for item in (summary.get("top_dirs") or [])
        if str(item).strip()
        and str(item).strip() not in {"tests", "test", ".agent"}
    ]
    files = [
        str(item).strip().strip("/")
        for item in (summary.get("top_files") or [])
        if str(item).strip() and not str(item).startswith(".")
    ]
    scope = [f"{directory}/" for directory in dirs] if dirs else files
    if not scope:
        return None
    return {
        "id": "implement-1",
        "role": "implement",
        "goal": request or "完成用户请求",
        "inputs": [],
        "acceptance": [],
        "depends_on": [],
        "write_scope": scope,
    }


PLAN_TASKS_PROMPT = """\
你是编码智能体的编排器。先定验收契约，再把任务拆成 1–{max_tasks} 个子任务：

{role_notes}

{write_rules}

契约（Contract）要求：
- goal：一句话可判定的最终结果；
- constraints：边界、禁止项、格式与范围；
- acceptance：至少一条 auto=true 的规则（测试退出码、文件存在、schema 等）；
- known / unknown：不确定且不许猜的项写入 unknown；unknown 非空时宿主会先向用户
  澄清，这一轮不会执行任何任务；
- side_effects：外部写清单；代码任务至少登记 write_scope 对应的文件写。

任务要求：
- 每个任务必须有一个清晰、可独立完成的目标；
- 每个任务的 acceptance 不能为空；可填 acceptance_refs 指向契约 acceptance 的下标；
- verifiable=false 的任务必须继续拆分；branching=unbounded 不允许，必须给出上界；
- 只有确实需要前序结果时才写 depends_on；
- `review` 通常应独立于 `test`（除非要专门审查测试结果），否则测试失败会把审查一起阻塞；
- 不要把一条连贯的功能线拆成多个重复的 explore；
- review/test 若只需要依赖任务的产出（即使它最终是 partial），把 depends_mode
  设为 "any"；其余任务保持 "full"（默认）。
- 只输出 JSON：
{{"contract": {{"goal": "...", "constraints": [], "acceptance":
  [{{"rule": "...", "auto": true}}], "known": {{}}, "unknown": [],
  "side_effects": []}},
  "tasks": [{{"id": "t1", "role": "explore", "goal": "...", "inputs": [],
  "acceptance": ["..."], "acceptance_refs": [0], "verifiable": true,
  "branching": "none", "depends_on": [], "depends_mode": "full",
  "write_scope": [], "sub_contract": null, "budget_slice": {{}}}}]}}
  # sub_orchestrator 任务把 sub_contract 填成
  # {{"goal": "...", "acceptance": [{{"rule": "...", "auto": true}}]}}
"""

_READ_ONLY_ROLE_NOTES = """\
- `explore`：定位/理解代码。给出 goal、inputs（优先看的文件/目录）、acceptance。
- `test`：运行项目现有测试并总结失败项。无需 inputs。
- `review`：对 inputs 中的文件做只读代码审查，返回风险/遗漏。不要修改文件。
- `test`/`review` 依赖实现任务时可用 depends_mode="any"：实现任务的产出
  （文件/摘要）已经可用即可，不要求它通过完整验证。"""

_IMPLEMENT_ROLE_NOTES = """\
- `implement`：修改 `write_scope` 内的文件完成任务。必须给出 write_scope
  （文件或目录，例如 "app/reporting.py" 或 "app/handlers/"）。
- `explore` / `test` / `review`：只读辅助任务，不能修改文件。
- `test`/`review` 依赖 implement 时可用 depends_mode="any" 消费 partial 产出。"""

_READ_ONLY_RULES = "- 只允许 explore / test / review，**不要生成实现/修改任务**。"

_IMPLEMENT_RULES = """\
- 允许 explore / test / review / implement。
- 每个 implement 必须写 write_scope；同一 stage 的不同 implement 的
  write_scope **不能重叠**。
- 如果用户请求点名了具体文件（例如「在 app/alpha.py 实现…」），write_scope
  必须**精确到这些文件**，不要用整个目录。
- implement 只改源码，不要改测试文件（除非任务明确要求）。"""

_NO_SEQUENTIAL_WRITE_RULES = """\
- implement 任务之间**不能有 depends_on**（它们基于同一个 HEAD 并发修改）。"""

_SEQUENTIAL_WRITE_RULES = """\
- 默认仍让 implement 互相独立；只有确实需要"后一步基于前一步产出"时，
  才给后一个 implement 更大的 `stage`，并在 `depends_on` 里引用前一个
  implement。依赖的 implement 的 stage **必须严格更小**。
- 同一 stage 的 implement 仍然不能互相依赖，write_scope 也不能重叠；
  跨 stage 允许写范围重叠。跨 stage 依赖使用 `depends_mode="any"`：
  前一波补丁合并后即可继续，即使它自己的内部验证是 partial。"""

_DOCUMENT_ROLE_NOTES = """\
- `document`：读取一份文档（inputs 里放路径），提取大纲、关键点、表格与引用锚点。
  没有 inputs 时表示“汇总其他任务的结果”。
- `vision`：理解一张图片（inputs 里放路径），提取图中文字、表格、图表或界面信息。
- `review`：校验报告的引用锚点、章节与格式；inputs 必须放报告路径，
  不修改文件。
- 汇总任务 depends_mode 用 "any"：单份文档失败不应阻塞整体，但要在结果里说明缺口。"""

_AUTHOR_ROLE_NOTE = """\
- `author`：根据依赖任务的摘要/引用撰写报告。必须给出 write_scope（默认报告目录）、
  output_format（md/docx/pdf）与 output_path；一个 author 只产出一个交付文件。
  用户提供报告模板时填 `template`（工作区相对路径）。
  用户明确要求多种格式时，为每种格式各建一个 author 任务（最多 3 个），
  它们会串行执行。"""

_DOCUMENT_RULES = """\
- 允许 document / vision / review{author}。
- 每份文档或图片单独一个任务，inputs 只放该文件的相对路径。
- 先并行提取（stage 0），再用一个 document 汇总任务（stage 1），
  汇总 depends_on 所有提取任务且 depends_mode="any"。
- 不要生成 implement 任务；不要修改源码。"""

_SUB_ROLE_NOTE = """\
- `sub_orchestrator`：仅当子任务确实需要**独立验收契约和检查点**时才用。
  必须提供 `sub_contract`（goal/acceptance/constraints/unknown），并保持只读；
  子编排器不能再派生子编排器。能用阶段门 + 不同 Worker 池完成的任务不要嵌套。"""

_DOCUMENT_AUTHOR_RULES = """\
- author 依赖汇总任务（depends_on=["summary"]，depends_mode="full"）。
- author 的 write_scope 只能是报告目录；output_format 按用户指定，
  未指定时按上下文二选一，无法判断用 md；只产出一个文件。
- 用户明确要求多个格式时才生成多个 author 任务。"""


def _default_document_tasks(
    request: str,
    summary: dict[str, Any],
    settings: Settings,
    *,
    allow_author: bool,
) -> list[dict[str, Any]] | None:
    """规划降级时的确定性文档任务图。"""
    docs = [
        str(item)
        for item in (
            list(summary.get("uploads") or [])
            + list(summary.get("documents") or [])
        )
        if str(item).strip()
    ]
    images = [
        str(item) for item in (summary.get("images") or []) if str(item).strip()
    ]
    limit = max(1, int(getattr(settings, "orchestrator_max_tasks", 6)))
    # 留三个位置给 summary/author/review。
    slots = max(limit - 3, 1)
    max_docs = min(
        slots,
        int(getattr(settings, "orchestrator_document_max_docs", 10)),
    )
    max_images = min(
        slots,
        int(getattr(settings, "orchestrator_document_max_images", 20)),
    )
    docs = list(dict.fromkeys(docs))[:max_docs]
    images = list(dict.fromkeys(images))[
        : max(min(slots - len(docs), max_images), 0)
    ]
    tasks: list[dict[str, Any]] = []
    for index, path in enumerate(docs, 1):
        tasks.append(
            {
                "id": f"doc-{index}",
                "role": "document",
                "goal": f"读取并提炼 {path} 的大纲与关键点",
                "inputs": [path],
                "acceptance": ["给出带页码/工作表/幻灯片锚点的关键点"],
                "depends_on": [],
                "stage": 0,
            }
        )
    for index, path in enumerate(images, 1):
        tasks.append(
            {
                "id": f"img-{index}",
                "role": "vision",
                "goal": f"理解图片 {path} 的内容并提取关键信息",
                "inputs": [path],
                "acceptance": ["给出描述与图中文字/图表信息"],
                "depends_on": [],
                "stage": 0,
            }
        )
    if not tasks:
        return None
    ids = [str(task["id"]) for task in tasks]
    tasks.append(
        {
            "id": "summary",
            "role": "document",
            "goal": f"汇总以上文档/图片的关键点，去重并建立引用索引：{request}",
            "inputs": [],
            "acceptance": ["每条结论带来源路径与锚点"],
            "depends_on": ids,
            "depends_mode": "any",
            "stage": 1,
        }
    )
    if allow_author:
        from ubismart.tools.report import (
            resolve_output_formats,
            resolve_required_sections,
        )

        formats = resolve_output_formats(request)
        required_sections = resolve_required_sections(request)
        report_dir = str(
            getattr(settings, "report_output_dir", ".agent/artifacts/reports")
        ).strip("/")
        author_ids: list[str] = []
        author_paths: list[str] = []
        for index, fmt in enumerate(formats, 1):
            author_id = "author" if len(formats) == 1 else f"author-{index}"
            output_path = (
                f"{report_dir}/report.{fmt}"
                if len(formats) == 1
                else f"{report_dir}/report-{index}.{fmt}"
            )
            author_ids.append(author_id)
            author_paths.append(output_path)
            tasks.append(
                {
                    "id": author_id,
                    "role": "author",
                    "goal": f"根据汇总结果撰写 {fmt.upper()} 报告：{request}",
                    "inputs": [],
                    "acceptance": [f"生成 {output_path}", "引用可追溯"],
                    "depends_on": ["summary"],
                    "stage": 2,
                    "write_scope": [report_dir],
                    "output_format": fmt,
                    "output_path": output_path,
                    "required_sections": required_sections,
                }
            )
        tasks.append(
            {
                "id": "review",
                "role": "review",
                "goal": "校验报告引用、章节与格式",
                "inputs": author_paths,
                "acceptance": ["引用锚点存在", "文件可打开"],
                "depends_on": author_ids,
                "depends_mode": "any",
                "stage": 3,
                "required_sections": required_sections,
            }
        )
    return tasks


def _completed_view(
    tasks: list[dict[str, Any]],
    status: dict[str, str],
    results: list[dict[str, Any]],
) -> str:
    """给重规划模型看的「已完成，不要重复」清单。"""
    latest: dict[str, dict[str, Any]] = {}
    for result in results:
        task_id = str(result.get("task_id", ""))
        previous = latest.get(task_id)
        if previous is None or int(result.get("attempt", 1)) >= int(
            previous.get("attempt", 1)
        ):
            latest[task_id] = result
    lines: list[str] = []
    for task in tasks:
        task_id = str(task.get("id", ""))
        item = latest.get(task_id) or {}
        summary = str(item.get("summary", "")).strip()[:160]
        merged = "，已合并" if item.get("merged") else ""
        lines.append(
            f"- {task_id} ({task.get('role', '')}/{status.get(task_id, '')})"
            f"{merged}: {summary}"
        )
    return "\n".join(lines) or "（无）"


def _ensure_repo_map(
    summary: dict[str, Any],
    repo_map_builder: Callable[[str, str], dict[str, Any]] | None,
    request: str,
    knowledge_run_id: str = "",
) -> None:
    """按需补建 repo_map，并原地写入 `summary`。

    deep 模式需要架构信号时同步调用；失败按空串继续，worker 仍可从零
    搜索。副作用是修改传入的 `summary`。
    """
    # lazy 模式下 survey 没有构建 repo_map；确认要编排后在这里补一次，
    # 失败按空串继续（worker 仍可从零搜索）。
    if repo_map_builder is None or summary.get("repo_map"):
        return
    try:
        summary.update(
            repo_map_builder(request, knowledge_run_id) or {}
        )
    except Exception:  # noqa: BLE001 - 索引失败不阻断规划
        pass


def _plan_windows(
    settings: Settings, contract_waves: list[Any]
) -> tuple[bool, int]:
    """计算生效的顺序写开关与最大写波次数。

    变更契约本身含多波时强制开启顺序写；最大 stage 取配置、deep 模式与
    契约波次三者的较大值，避免契约波次被配置截断。
    """
    effective_sequential = bool(
        settings.orchestrator_sequential_writes or len(contract_waves) > 1
    )
    effective_max_stages = max(
        int(settings.orchestrator_max_write_stages or 2),
        int(settings.deep_max_write_stages or 4) if contract_waves else 0,
        len(contract_waves),
    )
    return effective_sequential, effective_max_stages


def _prepare_tasks(
    raw: list[Any],
    contract_waves: list[Any],
    contract: dict[str, Any],
    effective_max_stages: int,
) -> list[dict[str, Any]]:
    """转成 dict，并在有契约时按波次分 stage。"""
    data = [
        item.model_dump()
        if hasattr(item, "model_dump")
        else dict(item)
        for item in raw
    ]
    if contract_waves:
        apply_change_contract(
            data,
            contract,
            max_stages=effective_max_stages,
        )
    return data


def _salvage_task_graph(
    tasks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """修掉宿主可以确定性纠正的规划噪音，避免为它们再问一次模型。

    只处理安全、无歧义的修正：

    - 自依赖 / 指向不存在任务的依赖直接丢弃；
    - 只读角色声明的 `write_scope` 直接清空（收紧权限）；
    - implement 的 `depends_mode` 先归一为 full（顺序写随后会改成 any）。

    其它结构错误仍交给 `validate_tasks`，再走修复或确定性降级。
    """
    known = {
        str(task.get("id", "")).strip()
        for task in tasks
        if isinstance(task, dict)
    }
    known.discard("")
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id", "")).strip()
        deps = [str(item) for item in (task.get("depends_on") or [])]
        task["depends_on"] = [
            dep for dep in deps if dep and dep != task_id and dep in known
        ]
        role = str(task.get("role", "explore")).strip()
        if role not in {"implement", "author"} and task.get("write_scope"):
            task["write_scope"] = []
        if role == "implement":
            task["depends_mode"] = "full"
    return tasks


def _known_task_path(
    path: str, summary: dict[str, Any], *, allow_root_file: bool
) -> bool:
    """判断任务给的路径是否可能存在于工作区。

    `allow_root_file` 区分 inputs 与 write_scope：输入的根文件无法用目录
    列表判断，宁可保留；write_scope 的根目录必须能在 top_dirs 找到。
    """
    text = str(path).strip().replace("\\", "/").lstrip("./").rstrip("/")
    if not text:
        return True
    top_files = {
        str(item).strip()
        for item in (summary.get("top_files") or [])
        if str(item).strip()
    }
    if text in top_files:
        return True
    # 会话上传/附件与 survey 已识别的文档不在 top_dirs 里，必须保留。
    if text.startswith(".agent/"):
        return True
    for key in ("documents", "images", "uploads"):
        if text in {
            str(item).strip()
            for item in (summary.get(key) or [])
            if str(item).strip()
        }:
            return True
    top_dirs = {
        str(item).strip().strip("/")
        for item in (summary.get("top_dirs") or [])
        if str(item).strip()
    }
    if "/" not in text:
        # 输入的根文件无法用 top_dirs 判断，宁可保留；write_scope 的
        # 根目录必须能在 top_dirs 里找到。
        return allow_root_file or text in top_dirs
    # 目录列表被截断到前 20 个时信号不足，不做猜测。
    if len(top_dirs) < 5:
        return True
    return text.split("/", 1)[0] in top_dirs


def _filter_task_paths(
    tasks: list[dict[str, Any]], summary: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """丢弃明显不存在的 inputs/write_scope，减少编造路径导致的空跑。"""
    if not summary or not summary.get("top_dirs"):
        return tasks, []
    removed: list[str] = []
    for task in tasks:
        for key in ("inputs", "write_scope"):
            kept: list[str] = []
            for item in task.get(key) or []:
                text = str(item)
                if _known_task_path(
                    text,
                    summary,
                    allow_root_file=key == "inputs",
                ):
                    kept.append(text)
                else:
                    removed.append(text)
            task[key] = kept
    return tasks, removed


def _validate_plan_tasks(
    raw: list[Any],
    *,
    contract_waves: list[Any],
    contract: dict[str, Any],
    effective_max_stages: int,
    request: str,
    settings: Settings,
    write_mode: bool,
    author_mode: bool,
    effective_sequential: bool,
    repo_summary: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    """准备、裁剪路径后做一次完整的宿主校验。

    返回 (tasks, degraded, errors)；degraded=True 表示校验失败或模型自报
    降级，调用方据此决定修复或兜底。被丢弃的路径会作为提示写回 errors。
    """
    prepared, removed = _filter_task_paths(
        _prepare_tasks(
            raw, contract_waves, contract, effective_max_stages
        ),
        repo_summary or {},
    )
    tasks, degraded, errors = validate_tasks(
        _salvage_task_graph(prepared),
        request=request,
        max_tasks=settings.orchestrator_max_tasks,
        allow_write=write_mode,
        allow_overlap=settings.orchestrator_allow_overlap,
        allow_author=author_mode,
        max_documents=settings.orchestrator_document_max_docs,
        max_images=settings.orchestrator_document_max_images,
        allow_sequential_write=effective_sequential,
        max_write_stages=effective_max_stages,
    )
    if removed:
        errors = [
            *errors,
            "已忽略不存在的路径："
            + "、".join(sorted(set(removed))[:8]),
        ]
    return tasks, degraded, errors


def _write_mode(
    state: AgentState,
    *,
    allow_write: bool,
    settings: Settings,
    merged_any: bool,
    fix_mode: bool,
) -> bool:
    """是否以写模式规划。

    需要允许写、写开关打开、处于写工作流，且未合并过补丁；已合并实现
    补丁后默认禁止再写，只有修复轮例外，避免在已有补丁上重复铺开写入。
    """
    return bool(
        allow_write
        and settings.orchestrator_write_enabled
        and state.get("workflow")
        in {"orchestrated_implement", "architecture_change"}
        and (not merged_any or fix_mode)
    )


def _role_rules(
    settings: Settings,
    *,
    document_mode: bool,
    author_mode: bool,
    write_mode: bool,
) -> tuple[str, str]:
    """按模式拼出角色说明与写入规则，塞进规划提示。

    文档模式优先于写模式：文档管线即便允许 author 写报告，也不走源码
    写入规则。返回 (role_notes, write_rules)。
    """
    if document_mode:
        role_notes = _DOCUMENT_ROLE_NOTES
        if author_mode:
            role_notes += "\n" + _AUTHOR_ROLE_NOTE
        write_rules = _DOCUMENT_RULES.format(
            author=" / author" if author_mode else ""
        )
        if author_mode:
            write_rules += "\n" + _DOCUMENT_AUTHOR_RULES
        return role_notes, write_rules
    if write_mode:
        role_notes = _IMPLEMENT_ROLE_NOTES
        write_rules = _IMPLEMENT_RULES + "\n" + (
            _SEQUENTIAL_WRITE_RULES
            if settings.orchestrator_sequential_writes
            else _NO_SEQUENTIAL_WRITE_RULES
        )
        if settings.orchestrator_allow_overlap:
            write_rules += (
                "\n- 允许不同 implement 修改同一文件；"
                "宿主会用 3-way 合并；"
                "冲突时只回滚冲突文件所在分量。"
            )
        return role_notes, write_rules
    return _READ_ONLY_ROLE_NOTES, _READ_ONLY_RULES


def _build_plan_body(
    *,
    request: str,
    session_brief: str,
    recovery_notice: str,
    summary: dict[str, Any],
    state: AgentState,
    replan_mode: bool,
    fix_mode: bool,
    completed_tasks: list[dict[str, Any]],
    existing_status: dict[str, str],
    results: list[dict[str, Any]],
    merged_any: bool,
) -> str:
    """组装规划 prompt 的用户消息正文。

    依次注入请求、当前契约（用户 patch 后）、会话约束、恢复提示、仓库
    画像与工作流；replan 附“已完成不要重复”清单，fix 时收窄为只修失败项。
    """
    body = f"用户请求：{request}\n\n"
    current_contract = state.get("contract") or {}
    if isinstance(current_contract, dict) and current_contract:
        body += (
            "当前验收契约（用户 patch 后，以此为准）：\n"
            + json.dumps(current_contract, ensure_ascii=False, default=str)[:2_000]
            + "\n\n"
        )
    if session_brief:
        body += (
            "之前轮次的会话约束（继续遵守）：\n"
            f"{session_brief}\n\n"
        )
    if recovery_notice:
        body += f"上次运行中断的恢复提示：\n{recovery_notice}\n\n"
    body += (
        f"仓库画像：{compact_repo_summary(summary)}\n\n"
        f"工作流：{state.get('workflow', '')}\n\n"
    )
    if replan_mode:
        body += (
            "用户要求重新规划剩余工作。以下任务已经完成，不要重复：\n"
            f"{_completed_view(completed_tasks, existing_status, results)}\n\n"
        )
        if merged_any:
            body += (
                "注意：已有实现补丁合并；"
                "新增任务只能使用 explore/test/review。\n\n"
            )
    if fix_mode:
        body += (
            "这是自动验证失败后的修复轮：只生成针对失败项的 implement "
            "任务，不要重做已经完成的功能，也不要重新规划整个请求。\n\n"
        )
    body += "请生成任务图。"
    return body


async def _invoke_plan(
    structured: Any,
    *,
    prompt: str,
    body: str,
    config: RunnableConfig,
    settings: Settings,
    retry_events: list[dict[str, Any]],
    label: str,
) -> Any:
    """带重试地调用一次结构化规划。

    重试交给 `retry_async`（外层不再叠加），重试事件追加到 `retry_events`
    供审计；异常向上抛，由调用方决定降级。
    """
    return await retry_async(
        lambda: structured.ainvoke(
            [
                SystemMessage(content=prompt),
                HumanMessage(content=body),
            ],
            config,
        ),
        attempts=settings.retry_attempts,
        base_delay=settings.retry_base_delay_s,
        max_delay=settings.retry_max_delay_s,
        max_total_wait=settings.retry_max_total_wait_s,
        on_retry=retry_events.append,
        label=label,
    )


async def _acquire_tasks(
    *,
    prefetched: list[dict[str, Any]],
    replan_mode: bool,
    state: AgentState,
    structured: Any,
    prompt: str,
    body: str,
    config: RunnableConfig,
    settings: Settings,
    request: str,
    write_mode: bool,
    author_mode: bool,
    contract_waves: list[Any],
    contract: dict[str, Any],
    effective_sequential: bool,
    effective_max_stages: int,
    retry_events: list[dict[str, Any]],
    repo_summary: dict[str, Any],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    bool,
    list[str],
    dict[str, Any],
]:
    """获取一次任务图：优先复用预取结果，否则调用规划 LLM。

    返回 (raw_tasks, tasks, degraded, errors, raw_contract)。预取路径不再
    付第二次 LLM 往返；LLM 调用失败时以空列表走校验降级，而不是抛出。
    `raw_tasks` 保留给后续带错误反馈的修复轮。
    """
    def validate(raw: list[Any]) -> tuple[list[dict[str, Any]], bool, list[str]]:
        """用当前契约参数校验原始任务并返回可用任务。"""
        return _validate_plan_tasks(
            raw,
            contract_waves=contract_waves,
            contract=contract,
            effective_max_stages=effective_max_stages,
            request=request,
            settings=settings,
            write_mode=write_mode,
            author_mode=author_mode,
            effective_sequential=effective_sequential,
            repo_summary=repo_summary,
        )

    if prefetched and not replan_mode:
        # select_workflow 已经把任务图一并返回；不要再付一次 LLM 往返。
        tasks, degraded, errors = validate(prefetched)
        degraded = degraded or bool(state.get("prefetched_degraded"))
        return (
            prefetched,
            tasks,
            degraded,
            errors,
            dict(state.get("prefetched_contract") or {}),
        )
    try:
        graph = await _invoke_plan(
            structured,
            prompt=prompt,
            body=body,
            config=config,
            settings=settings,
            retry_events=retry_events,
            label="plan_tasks",
        )
        raw_tasks = [task.model_dump() for task in graph.tasks]
        tasks, degraded, errors = validate(raw_tasks)
        degraded = degraded or bool(graph.degraded)
        raw_contract = (
            graph.contract.model_dump()
            if getattr(graph, "contract", None) is not None
            else {}
        )
        return raw_tasks, tasks, degraded, errors, raw_contract
    except Exception:  # noqa: BLE001 - 规划失败降级
        tasks, degraded, errors = validate([])
        return [], tasks, degraded, errors, {}


async def _repair_degraded_plan(
    *,
    structured: Any,
    prompt: str,
    body: str,
    config: RunnableConfig,
    settings: Settings,
    retry_events: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    degraded: bool,
    errors: list[str],
    raw_tasks: list[dict[str, Any]],
    request: str,
    write_mode: bool,
    author_mode: bool,
    contract_waves: list[Any],
    contract: dict[str, Any],
    effective_sequential: bool,
    effective_max_stages: int,
    repo_summary: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool, list[str], dict[str, Any]]:
    """把校验错误反馈给模型，请求一次完整重规划。

    仅在首次校验失败时调用；修复结果仍需重新过宿主校验。返回更新后的
    (tasks, degraded, errors, contract)；修复失败时保留原任务/错误，并
    把修复错误追加进去。
    """
    # 校验失败时先给模型一次带错误反馈的修复机会；仍然失败才走
    # 确定性降级（write/document 的单任务兜底）。所有修复结果仍需
    # 重新经过 host 校验，安全边界不变。
    repair_note = (
        "\n\n上次任务图未通过宿主校验，请修正后重新输出**完整**任务图。\n"
        "校验错误：\n"
        + "\n".join(f"- {item}" for item in errors[:10])
        + "\n\n上次任务图：\n"
        + json.dumps(raw_tasks, ensure_ascii=False, default=str)[:4_000]
    )
    repaired_graph: TaskGraph | None = None
    try:
        repaired_graph = await _invoke_plan(
            structured,
            prompt=prompt + repair_note,
            body=body,
            config=config,
            settings=settings,
            retry_events=retry_events,
            label="plan_tasks_repair",
        )
    except Exception:  # noqa: BLE001 - 修复失败按原降级处理
        repaired_graph = None
    if repaired_graph is None:
        return tasks, degraded, errors, {}
    repaired_tasks, repaired_degraded, repaired_errors = _validate_plan_tasks(
        [task.model_dump() for task in repaired_graph.tasks],
        contract_waves=contract_waves,
        contract=contract,
        effective_max_stages=effective_max_stages,
        request=request,
        settings=settings,
        write_mode=write_mode,
        author_mode=author_mode,
        effective_sequential=effective_sequential,
        repo_summary=repo_summary,
    )
    repaired_degraded = repaired_degraded or bool(repaired_graph.degraded)
    repaired_contract = (
        repaired_graph.contract.model_dump()
        if getattr(repaired_graph, "contract", None) is not None
        else {}
    )
    if not repaired_degraded:
        return (
            repaired_tasks,
            False,
            [f"初次校验失败（{len(errors)} 项），修复后通过"],
            repaired_contract,
        )
    return (
        tasks,
        degraded,
        errors + [f"修复仍失败：{item}" for item in repaired_errors[:5]],
        repaired_contract,
    )


def _fallback_write_plan(
    *,
    tasks: list[dict[str, Any]],
    degraded: bool,
    errors: list[str],
    request: str,
    summary: dict[str, Any],
    settings: Settings,
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    """写模式的确定性兜底：单个覆盖源码顶层目录的 implement。

    工作区没有可用 write_scope 时保留原任务并记一条错误；兜底图通过
    校验才置 degraded=True，否则回退到原错误。
    """
    fallback = _default_write_task(request, summary)
    if fallback is None:
        return (
            tasks,
            degraded,
            errors
            + ["写编排降级：工作区没有可用的顶层目录或文件作为 write_scope"],
        )
    tasks, fallback_degraded, fallback_errors = validate_tasks(
        [fallback],
        request=request,
        max_tasks=settings.orchestrator_max_tasks,
        allow_write=True,
    )
    if not fallback_degraded:
        return tasks, True, errors
    return tasks, degraded, errors + fallback_errors


def _document_cap_errors(
    summary: dict[str, Any], fallback_tasks: list[dict[str, Any]]
) -> list[str]:
    """记录文档/图片数量被上限截断的情况，供摘要说明缺口。"""
    available_docs = len(
        set(
            list(summary.get("uploads") or [])
            + list(summary.get("documents") or [])
        )
    )
    available_images = len(set(summary.get("images") or []))
    kept_docs = sum(
        1 for task in fallback_tasks if task["role"] == "document"
    )
    kept_images = sum(
        1 for task in fallback_tasks if task["role"] == "vision"
    )
    errors: list[str] = []
    if available_docs > kept_docs:
        errors.append(
            f"文档数 {available_docs} 超过上限，"
            f"已保留前 {kept_docs} 个；其余未进入本轮"
        )
    if available_images > kept_images:
        errors.append(
            f"图片数 {available_images} 超过上限，"
            f"已保留前 {kept_images} 个；其余未进入本轮"
        )
    return errors


def _fallback_document_plan(
    *,
    tasks: list[dict[str, Any]],
    degraded: bool,
    errors: list[str],
    request: str,
    summary: dict[str, Any],
    settings: Settings,
    author_mode: bool,
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    """文档模式的确定性兜底：每份文档/图片一个提取任务 + 汇总(+author)。

    兜底图通过校验即置 degraded=True 并返回，同时把数量截断写进 errors。
    """
    fallback_tasks = _default_document_tasks(
        request, summary, settings, allow_author=author_mode
    )
    if not fallback_tasks:
        return (
            tasks,
            degraded,
            errors + ["文档管线降级：没有找到可读取的文档/图片清单"],
        )
    tasks, fallback_degraded, fallback_errors = validate_tasks(
        fallback_tasks,
        request=request,
        max_tasks=settings.orchestrator_max_tasks,
        allow_write=False,
        allow_author=author_mode,
    )
    if not fallback_degraded:
        degraded = True
    else:
        errors = errors + fallback_errors
    errors = errors + _document_cap_errors(summary, fallback_tasks)
    return tasks, degraded, errors


def _should_add_explore_tests(
    *,
    degraded: bool,
    write_mode: bool,
    document_mode: bool,
    tasks: list[dict[str, Any]],
    settings: Settings,
) -> bool:
    """只读单任务计划是否需要补一个“定位相关测试”的 explore。"""
    return bool(
        not degraded
        and not write_mode
        and not document_mode
        and len(tasks) == 1
        and settings.orchestrator_add_explore_tests
    )


def _append_explore_test(
    tasks: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """追加一个 explore 任务，id 冲突时加 `-2` 后缀。"""
    used = {task["id"] for task in tasks}
    extra_id = "explore-tests"
    while extra_id in used:
        extra_id += "-2"
    tasks.append(
        {
            "id": extra_id,
            "role": "explore",
            "goal": "定位与用户请求相关的测试文件，并总结现有断言/期望行为",
            "inputs": [],
            "acceptance": ["列出相关测试文件与关键断言"],
            "depends_on": [],
        }
    )
    return tasks


def _prefix_task_ids(
    tasks: list[dict[str, Any]], prefix: str
) -> list[dict[str, Any]]:
    """给任务 id 加前缀并同步改写 depends_on，避免跨轮撞 id。"""
    mapping = {str(task["id"]): f"{prefix}{task['id']}" for task in tasks}
    for task in tasks:
        old_id = str(task["id"])
        task["id"] = mapping[old_id]
        task["depends_on"] = [
            mapping.get(str(dep), str(dep))
            for dep in task.get("depends_on") or []
        ]
    return tasks


def _apply_replan(
    tasks: list[dict[str, Any]],
    completed_tasks: list[dict[str, Any]],
    state: AgentState,
    settings: Settings,
) -> tuple[list[dict[str, Any]], str]:
    """重规划：新任务加 `r<N>-` 前缀，拼到已完成任务之后并按上限截断。

    已完成任务原样保留，保证 fan-in 仍能看到旧结果；返回 (tasks, 修订原因)。
    """
    prefix = f"r{int(state.get('steering_replans', 1))}-"
    tasks = _prefix_task_ids(tasks, prefix)
    cap = max(settings.orchestrator_max_tasks - len(completed_tasks), 1)
    tasks = completed_tasks + tasks[:cap]
    revised_reason = (
        f"用户要求重规划：保留 {len(completed_tasks)} 个已完成任务，"
        f"新增 {len(tasks) - len(completed_tasks)} 个"
    )
    return tasks, revised_reason


def _fix_prefix(state: AgentState) -> str:
    """修复轮的任务 id 前缀，按已用修复轮次编号。"""
    return f"fx{max(1, int(state.get('orchestrator_fix_rounds_used', 1)))}-"


_IMPLEMENT_REPO_MAP_CHARS = 1_500
_IMPLEMENT_REPO_MAP_MIN_LINES = 8


def _implement_repo_map(repo_map: str, task: dict[str, Any]) -> str:
    """按写范围裁剪 implement 任务的 repo_map。

    explore/review 需要完整结构来定位；implement 的目标文件已由计划的
    `write_scope` / `inputs` 显式给出，整段 4k 复制到每个写 worker 只是
    重复计费。命中行太少时退回完整 map —— 裁剪过度会让 worker 找不到目标。
    """
    if len(repo_map) <= _IMPLEMENT_REPO_MAP_CHARS:
        return repo_map
    hints: list[str] = []
    for item in [
        *(task.get("write_scope") or []),
        *(task.get("inputs") or []),
    ]:
        text = str(item).strip().lower().replace("\\", "/").lstrip("./")
        if text:
            hints.append(text)
    if not hints:
        return repo_map
    selected = [
        line
        for line in repo_map.splitlines()
        if any(
            hint in line.lower().replace("\\", "/").lstrip("./")
            for hint in hints
        )
    ]
    if len(selected) < _IMPLEMENT_REPO_MAP_MIN_LINES:
        return repo_map
    text = "\n".join(selected)
    if len(text) > _IMPLEMENT_REPO_MAP_CHARS:
        text = text[:_IMPLEMENT_REPO_MAP_CHARS] + (
            "\n…（repo map 已按写范围裁剪）"
        )
    return text


def _attach_task_context(
    tasks: list[dict[str, Any]],
    summary: dict[str, Any],
    state: AgentState,
) -> None:
    """把 repo_map（implement 按写范围裁剪）与知识产物 run id 下发到任务。"""
    # repo map / 知识产物 run id 随任务下发。
    repo_map = str(summary.get("repo_map") or "").strip()
    knowledge_run_id = str(
        state.get("knowledge_run_id")
        or summary.get("knowledge_run_id")
        or ""
    ).strip()
    if repo_map:
        for task in tasks:
            task["repo_map"] = (
                _implement_repo_map(repo_map, task)
                if task.get("role") == "implement"
                else repo_map
            )
    if knowledge_run_id:
        for task in tasks:
            task["knowledge_run_id"] = knowledge_run_id


def _initial_status(
    tasks: list[dict[str, Any]],
    completed_tasks: list[dict[str, Any]],
    existing_status: dict[str, str],
) -> dict[str, str]:
    """新任务图的状态表：已完成任务沿用旧状态，其余从 pending 开始。"""
    keep_ids = {task["id"] for task in completed_tasks}
    return {
        task["id"]: (
            existing_status.get(task["id"], "pending")
            if task["id"] in keep_ids
            else "pending"
        )
        for task in tasks
    }


def make_plan_tasks_node(
    llm: BaseChatModel,
    settings: Settings,
    *,
    allow_write: bool = False,
    repo_map_builder: Callable[[str, str], dict[str, Any]] | None = None,
) -> Callable[[AgentState, RunnableConfig], Awaitable[dict[str, Any]]]:
    """构造 `plan_tasks` 节点。

    外层负责重试，因此这里不再叠加重试。返回的节点把规划结果写成窄状态，
    供 scheduler 与后续 fan-in 使用。
    """
    # 外层 retry_async 已经负责重试；不要再叠一层。
    structured = with_json_output(llm, TaskGraph)

    async def plan_tasks(
        state: AgentState, config: RunnableConfig
    ) -> dict[str, Any]:
        """规划入口：按模式获取/校验/修复任务图，产出契约、评审与预估。"""
        request = request_of(state)
        summary = dict(state.get("repo_summary") or {})
        knowledge_run_id = str(
            state.get("knowledge_run_id")
            or summary.get("knowledge_run_id")
            or ""
        ).strip()
        # deep 模式下 repo_map 会产出 change_contract / 架构简报，必须在
        # 读取契约前完成；非 deep 的 repo_map 只给 worker 定位用，移到
        # 规划 LLM 之后并发构建，避免挡在关键路径上。
        deep = bool(
            settings.deep_workflows_enabled
            and getattr(settings, "arch_workflow_enabled", False)
        )
        repo_map_task: (
            asyncio.Task[dict[str, Any]] | None
        ) = None
        if deep:
            _ensure_repo_map(
                summary, repo_map_builder, request, knowledge_run_id
            )
        elif (
            repo_map_builder is not None
            and not summary.get("repo_map")
        ):
            repo_map_task = asyncio.create_task(
                run_blocking(
                    repo_map_builder, request, knowledge_run_id
                )
            )
        contract = dict(
            state.get("change_contract")
            or summary.get("change_contract")
            or {}
        )
        contract_waves = contract.get("waves") or []
        effective_sequential, effective_max_stages = _plan_windows(
            settings, contract_waves
        )
        session_brief = str(state.get("session_brief") or "").strip()
        recovery_notice = str(state.get("recovery_notice") or "").strip()
        replan_mode = bool(state.get("steering_replan"))
        fix_mode = bool(state.get("orchestrator_fix_mode"))
        existing_tasks = [dict(task) for task in (state.get("tasks") or [])]
        existing_status = dict(state.get("task_status") or {})
        results = state.get("worker_results") or []
        completed_tasks = [
            task
            for task in existing_tasks
            if existing_status.get(task["id"]) in {"success", "partial"}
        ]
        merged_any = any(
            result.get("role") == "implement" and result.get("merged")
            for result in results
        )
        write_mode = _write_mode(
            state,
            allow_write=allow_write,
            settings=settings,
            merged_any=merged_any,
            fix_mode=fix_mode,
        )
        document_mode = state.get("workflow") == "document_pipeline"
        author_mode = bool(document_mode and allow_write and not merged_any)
        # 修复轮只修失败项：给模型的计划上限压到 3，避免重新铺开整个任务。
        plan_max_tasks = (
            min(settings.orchestrator_max_tasks, 3)
            if fix_mode
            else settings.orchestrator_max_tasks
        )
        role_notes, write_rules = _role_rules(
            settings,
            document_mode=document_mode,
            author_mode=author_mode,
            write_mode=write_mode,
        )
        if settings.orchestrator_nested_enabled:
            role_notes += "\n" + _SUB_ROLE_NOTE
        body = _build_plan_body(
            request=request,
            session_brief=session_brief,
            recovery_notice=recovery_notice,
            summary=summary,
            state=state,
            replan_mode=replan_mode,
            fix_mode=fix_mode,
            completed_tasks=completed_tasks,
            existing_status=existing_status,
            results=results,
            merged_any=merged_any,
        )
        prompt = PLAN_TASKS_PROMPT.format(
            max_tasks=plan_max_tasks,
            role_notes=role_notes,
            write_rules=write_rules,
        )

        retry_events: list[dict[str, Any]] = []
        prefetched = [
            dict(task) for task in (state.get("prefetched_tasks") or [])
        ]
        (
            raw_tasks,
            tasks,
            degraded,
            errors,
            raw_contract,
        ) = await _acquire_tasks(
            prefetched=prefetched,
            replan_mode=replan_mode,
            state=state,
            structured=structured,
            prompt=prompt,
            body=body,
            config=config,
            settings=settings,
            request=request,
            write_mode=write_mode,
            author_mode=author_mode,
            contract_waves=contract_waves,
            contract=contract,
            effective_sequential=effective_sequential,
            effective_max_stages=effective_max_stages,
            retry_events=retry_events,
            repo_summary=summary,
        )

        if repo_map_task is not None:
            try:
                built = await repo_map_task
            except Exception:  # noqa: BLE001 - 索引失败不阻断规划
                built = {}
            if isinstance(built, dict):
                summary.update(built)

        if (
            degraded
            and raw_tasks
            and not replan_mode
            and settings.orchestrator_plan_repair
        ):
            tasks, degraded, errors, repaired_contract = (
                await _repair_degraded_plan(
                    structured=structured,
                    prompt=prompt,
                    body=body,
                    config=config,
                    settings=settings,
                    retry_events=retry_events,
                    tasks=tasks,
                    degraded=degraded,
                    errors=errors,
                    raw_tasks=raw_tasks,
                    request=request,
                    write_mode=write_mode,
                    author_mode=author_mode,
                    contract_waves=contract_waves,
                    contract=contract,
                    effective_sequential=effective_sequential,
                    effective_max_stages=effective_max_stages,
                    repo_summary=summary,
                )
            )
            if repaired_contract:
                raw_contract = repaired_contract

        if degraded and write_mode:
            tasks, degraded, errors = _fallback_write_plan(
                tasks=tasks,
                degraded=degraded,
                errors=errors,
                request=request,
                summary=summary,
                settings=settings,
            )

        if degraded and document_mode:
            tasks, degraded, errors = _fallback_document_plan(
                tasks=tasks,
                degraded=degraded,
                errors=errors,
                request=request,
                summary=summary,
                settings=settings,
                author_mode=author_mode,
            )

        if _should_add_explore_tests(
            degraded=degraded,
            write_mode=write_mode,
            document_mode=document_mode,
            tasks=tasks,
            settings=settings,
        ):
            tasks = _append_explore_test(tasks)

        revised_reason = ""
        if replan_mode:
            tasks, revised_reason = _apply_replan(
                tasks, completed_tasks, state, settings
            )

        if fix_mode and not replan_mode:
            # 修复轮复用同一条会话：给任务 id 加前缀，避免与上一轮的
            # worker_results 撞 id 导致 fan-in 只看到旧结果。
            tasks = _prefix_task_ids(tasks, _fix_prefix(state))

        # 完全重复的只读任务只保留一个；只删没有依赖方的任务，不改 depends_on。
        tasks, deduped_ids = dedupe_readonly_tasks(tasks)
        if deduped_ids:
            errors.append(
                "已去重重复只读任务：" + "、".join(deduped_ids[:5])
            )

        # S2/S4：先把契约补齐，再由独立 reviewer 只回答 pass/fail。
        # 评审失败或 unknown 非空都不会进入 scheduler（见 route_after_steering_plan）。
        task_contract = normalize_contract(
            raw_contract, request=request, tasks=tasks
        )
        # 用户 patch 过的契约字段优先于模型重写，避免一次 replan 把改道丢掉。
        existing_contract = state.get("contract") or {}
        preserve_contract = bool(replan_mode) or int(
            state.get("sub_depth", 0) or 0
        ) > 0
        if (
            preserve_contract
            and isinstance(existing_contract, dict)
            and existing_contract
        ):
            for key in ("goal", "constraints", "known", "unknown"):
                if key in existing_contract:
                    task_contract[key] = existing_contract[key]
        async def _estimate_card() -> dict[str, Any]:
            """S5 预估卡：规则先验 + 历史分桶，与评审并行；无任务时返回空。"""
            if not tasks or not settings.orchestrator_estimation_enabled:
                return {}
            estimator = Estimator.from_settings(settings)
            history: list[dict[str, Any]] = []
            if estimator.store is not None:
                history = await run_blocking(estimator.store.load)
            return await run_blocking(
                estimator.estimate,
                tasks,
                task_type=str(state.get("workflow") or "direct"),
                model=str(
                    settings.orchestrator_worker_model
                    or settings.deepseek_model
                ),
                history=history,
                role_models=role_models_from_settings(settings),
            )

        # 预估是只读的磁盘/分位数计算；与纯规则的计划评审并行。
        estimation_task = asyncio.create_task(_estimate_card())
        def _review() -> PlanReview:
            """确定性计划评审 + 嵌套约束校验；关闭评审时直接 pass。"""
            result = (
                review_plan(task_contract, tasks, request=request)
                if settings.orchestrator_plan_review
                else PlanReview(ok=True, reasons=[])
            )
            nested = validate_nested_plan(
                tasks,
                enabled=bool(settings.orchestrator_nested_enabled),
                depth=int(state.get("sub_depth", 0) or 0),
                max_depth=int(settings.orchestrator_max_depth or 1),
                max_fanout=int(settings.orchestrator_max_fanout or 1),
            )
            if nested:
                result = PlanReview(
                    ok=False, reasons=list(result.reasons) + nested
                )
            return result

        review = _review()
        if (
            not review.ok
            and settings.orchestrator_plan_repair
            and not replan_mode
        ):
            (
                repaired_tasks,
                repaired_degraded,
                repaired_errors,
                _repaired_contract,
            ) = await _repair_degraded_plan(
                structured=structured,
                prompt=prompt,
                body=body,
                config=config,
                settings=settings,
                retry_events=retry_events,
                tasks=tasks,
                degraded=True,
                errors=[
                    f"计划评审未通过：{item}" for item in review.reasons
                ],
                raw_tasks=raw_tasks,
                request=request,
                write_mode=write_mode,
                author_mode=author_mode,
                contract_waves=contract_waves,
                contract=contract,
                effective_sequential=effective_sequential,
                effective_max_stages=effective_max_stages,
                repo_summary=summary,
            )
            if not repaired_degraded:
                tasks = repaired_tasks
                review = _review()
                if review.ok:
                    errors.append("初次计划评审未通过，修复后通过")
                else:
                    degraded = True
                    errors.extend(
                        f"计划评审未通过：{item}"
                        for item in review.reasons
                    )
            else:
                degraded = True
                errors.extend(
                    f"计划评审未通过：{item}" for item in review.reasons
                )
                errors.extend(
                    f"评审修复仍失败：{item}"
                    for item in repaired_errors[:5]
                )
        elif not review.ok:
            degraded = True
            errors.extend(
                f"计划评审未通过：{item}" for item in review.reasons
            )
        if task_contract["unknown"]:
            errors.append(
                "契约存在未知项，等待用户澄清："
                + "；".join(task_contract["unknown"][:8])
            )

        # S5：规则先验 + 历史分桶；与计划评审并行执行。
        estimation_card = await estimation_task
        _attach_task_context(tasks, summary, state)
        parallel = parallel_stats(tasks)
        status = _initial_status(tasks, completed_tasks, existing_status)
        attempts = dict(state.get("task_attempts") or {})
        # 每次生成新任务图都递增；旧审批卡按 plan_version 失效。
        plan_version = int(state.get("plan_version", 0) or 0) + 1
        return {
            "tasks": tasks,
            "task_status": status,
            "task_attempts": attempts,
            "prefetched_tasks": [],
            "prefetched_contract": {},
            "prefetched_degraded": False,
            "orchestrator_degraded": degraded,
            "orchestrator_round": 0,
            "orchestrator_parallel_width": int(parallel["width"]),
            "orchestrator_parallel_gain": float(parallel["gain"]),
            "contract": task_contract,
            "contract_unknowns": list(task_contract["unknown"]),
            "contract_review": review.as_dict(),
            "plan_review_failed": not review.ok,
            "estimation_card": estimation_card,
            "plan_version": plan_version,
            # 新计划开始时清掉上一轮的停止标记，避免旧故障串到新运行。
            "steering_aborted": False,
            "steering_rollback_steps": 0,
            "budget_abort": {},
            "budget_snapshot": {},
            "control_checkpoints": [],
            "change_contract": (
                contract if write_mode and contract_waves else {}
            ),
            "wave_gates": [],
            "transient_retries": len(retry_events),
            "orchestrator_summary": "；".join(errors),
            "steering_replan": False,
            "workflow_revised_reason": revised_reason,
        }

    return plan_tasks
