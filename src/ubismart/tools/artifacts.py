"""工具的结构化产物（artifact）与其封装格式。

工具除了回灌给模型的文本，还要产出一份机器可读的结果。事件层据此渲染
时间线、审计层据此写日志 —— 都不需要去解析工具的文本输出。

为什么不用 LangChain 的 `response_format="content_and_artifact"`：
实测（langchain-core 1.6.6）`tool.invoke()` 只返回 content，artifact 被丢弃；
该语义只在 `ToolNode` 内部生效，而 `ToolNode` 在 langgraph 1.2.12 下无法脱离图单独调用。
这条契约是事件层与审计层的地基，不适合押在语义不明的框架行为上，
因此改为工具返回一个自描述的 JSON 封装，由宿主显式拆开。

封装格式：`{"text": <给模型看的文本>, "artifact": <结构化产物>}`
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

_TEXT_KEY = "text"
_ARTIFACT_KEY = "artifact"
_ENVELOPE_KEYS = {_TEXT_KEY, _ARTIFACT_KEY}


class ToolArtifact(BaseModel):
    """所有工具产物的共同基类。`kind` 是判别字段。"""

    kind: str = ""
    # auto / approved / denied / rejected —— 审计据此记账，见 sandbox/policy.py
    decision: str = "auto"
    # 工具调用耗时（宿主侧测量，所有工具统一）。
    duration_ms: int | None = None
    # 批量/多步操作部分成功（或回滚失败）：ok=False 但仍可能改过工作区，
    # 消费方必须把它当作 dirty，不能跳过验证。
    partial: bool = False


class ShellArtifact(ToolArtifact):
    """一次 shell 命令的产物。

    `rejected=True` 表示被安全策略拦下、命令**根本没有执行**；`timed_out`
    与 `exit_code` 分别表达超时和进程退出码，二者不能混为普通失败。
    """

    kind: Literal["shell"] = "shell"

    command: str = ""
    ok: bool = False
    exit_code: int | None = None
    timed_out: bool = False
    # 被安全策略拦下时为 True，此时命令根本没有执行
    rejected: bool = False
    level: int | None = None
    level_label: str = ""


class FileArtifact(ToolArtifact):
    """一次文件工具调用的产物（读、写、编辑、回滚、移动等）。

    `snapshot_id` 是留底标识，供 `file_restore` 回滚；`rejected=True` 表示
    被路径守卫或写保护拒绝，文件**未被触碰**。
    """

    kind: Literal["file"] = "file"

    path: str = ""
    # read / create / overwrite / edit
    action: str = ""
    ok: bool = False
    # 被路径守卫或规则拒绝时为 True，此时文件未被触碰
    rejected: bool = False
    bytes_written: int = 0
    lines_read: int = 0
    lines_total: int = 0
    added: int = 0
    removed: int = 0
    diff: str = ""
    snapshot_id: str | None = None


class CallArtifact(ToolArtifact):
    """既不是 shell 也不是文件工具的调用结果。

    典型场景是「被拒的 `git_commit` / `deps_install` / `run_tests`」：这些调用
    确实需要一个结构化产物，但它们既没有命令字符串（不可当 ShellArtifact），
    也没有文件路径（不可当 FileArtifact）。早先的实现一律塞进 FileArtifact，
    结果事件层把它们标成「文件工具」、审计里 `level` 也是错的。
    """

    kind: Literal["call"] = "call"

    tool: str = ""
    ok: bool = False
    # 被安全策略 / 审批拒绝时为 True，此时工具未被调用
    rejected: bool = False
    # 环境不具备该能力（例如未配置 LSP）：既不是成功，也不该算失败。
    skipped: bool = False
    level: int | None = None
    level_label: str = ""
    # 批量操作（file_edit_many）涉及的文件与合并 diff。
    files: list[str] = Field(default_factory=list)
    diff: str = ""
    # 批量操作里每个文件的独立改动，供事件层逐条发 FileChanged、审计层逐条落账。
    # 每项：path / action / added / removed / diff / snapshot_id。
    file_changes: list[dict[str, Any]] = Field(default_factory=list)


class InterruptedArtifact(ToolArtifact):
    """有副作用的调用执行到一半、结果未知时使用。

    与普通失败不同：`ok=None` 表示“不知道成没成”。事件层与审计层必须保留
    这个三态，不能退化成“成功”或“失败”。
    """

    kind: Literal["interrupted"] = "interrupted"
    tool: str = ""
    ok: bool | None = None
    interrupted: bool = True
    replayed: bool = False


class DocumentArtifact(ToolArtifact):
    """一次文档解析的产物。

    只记录元数据与锚点统计，不记录文档正文 —— 正文已经在工具文本里，
    审计/事件层需要的是「读了什么、读了多少、有没有截断」。
    """

    kind: Literal["document"] = "document"

    path: str = ""
    format: str = ""
    ok: bool = False
    rejected: bool = False
    size: int = 0
    sha256: str = ""
    title: str = ""
    pages: int = 0
    sheets: int = 0
    slides: int = 0
    blocks: int = 0
    chars: int = 0
    truncated: bool = False
    needs_ocr: bool = False
    scanned_pages: int = 0
    cached: bool = False
    image_path: str = ""
    image_paths: list[str] = Field(default_factory=list)
    attachments: int = 0
    warnings: list[str] = Field(default_factory=list)


class VisionArtifact(ToolArtifact):
    """一次图像理解的产物。"""

    kind: Literal["vision"] = "vision"

    path: str = ""
    ok: bool = False
    rejected: bool = False
    mime: str = ""
    size: int = 0
    width: int = 0
    height: int = 0
    description: str = ""
    findings: list[str] = Field(default_factory=list)
    error: str = ""


class DocumentEditArtifact(FileArtifact):
    """一次 Office 文档编辑的产物。

    继承 FileArtifact，复用 create/overwrite 的 FileChanged 事件与审计桥。
    编辑只写新路径，因此 action 固定为 create。
    """

    kind: Literal["document_edit"] = "document_edit"
    format: str = ""
    operations: int = 0
    replacements: int = 0
    warnings: list[str] = Field(default_factory=list)


class ReportArtifact(FileArtifact):
    """报告导出/校验的产物。

    继承 FileArtifact，让报告写入复用既有的 FileChanged 事件与审计桥；
    `action` 由导出工具设为 create/overwrite。校验产物使用 action="read"，
    不会触发文件变更事件。
    """

    kind: Literal["report"] = "report"

    # FileArtifact 已有 path / ok / rejected / snapshot_id 等字段。
    format: str = ""
    size: int = 0
    pages: int = 0
    font: str = ""
    warnings: list[str] = Field(default_factory=list)


class SubAgentArtifact(ToolArtifact):
    """一次子智能体运行的产物。

    主模型只看到 `summary` 等压缩信息；这里保留结构化结果供事件层与审计层使用。
    `tool_calls` 是子智能体实际执行过的只读工具调用，runtime 据此写逐条审计
    （带 `agent_id`），否则子智能体的动作在主审计里不可见。
    """

    kind: Literal["subagent"] = "subagent"

    agent_id: str = ""
    # 触发这次委派的 delegate tool_call id，用于把子智能体动作挂回主调用
    parent_call_id: str = ""
    role: str = "explore"
    goal: str = ""
    # success / partial / failed / cancelled
    status: Literal["success", "partial", "failed", "cancelled"] = "failed"
    summary: str = ""
    relevant_files: list[str] = Field(default_factory=list)
    findings: list[str] = Field(default_factory=list)
    # file:line 证据；宿主在回灌主模型前已校验路径存在。
    citations: list[dict[str, Any]] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    recommended_next_steps: list[str] = Field(default_factory=list)
    # Phase 4D：只读 worker 建议追加的任务（host 会校验/去重/限量）。
    proposed_tasks: list[dict[str, Any]] = Field(default_factory=list)
    rounds: int = 0
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    llm_ms: int = 0
    tool_ms: int = 0
    timed_out: bool = False
    error: str = ""


# kind 判别字段 → 具体模型类；parse_artifact 据此还原产物。
_ARTIFACT_TYPES: dict[str, type[ToolArtifact]] = {
    "shell": ShellArtifact,
    "file": FileArtifact,
    "call": CallArtifact,
    "interrupted": InterruptedArtifact,
    "document": DocumentArtifact,
    "document_edit": DocumentEditArtifact,
    "vision": VisionArtifact,
    "report": ReportArtifact,
    "subagent": SubAgentArtifact,
}


def parse_artifact(data: Any) -> ToolArtifact | None:
    """按 kind 还原工具产物；无法识别时返回 None。"""
    if not isinstance(data, dict):
        return None
    model = _ARTIFACT_TYPES.get(str(data.get("kind", "")))
    if model is None:
        return None
    try:
        return model.model_validate(data)
    except ValidationError:
        return None


def pack(text: str, artifact: BaseModel | dict[str, Any]) -> str:
    """把文本与产物封装成工具返回值。"""
    payload = artifact if isinstance(artifact, dict) else artifact.model_dump()
    return json.dumps({_TEXT_KEY: text, _ARTIFACT_KEY: payload}, ensure_ascii=False)


def unpack(raw: Any) -> tuple[str, dict[str, Any] | None]:
    """拆开工具返回值。

    非封装格式（不带 artifact 的工具）原样返回，artifact 为 None。
    键集合必须严格匹配，避免误吞工具自己返回的合法 JSON。
    """
    if not isinstance(raw, str):
        return str(raw), None
    try:
        data = json.loads(raw)
    except ValueError:
        return raw, None
    if not isinstance(data, dict) or set(data) != _ENVELOPE_KEYS:
        return raw, None
    artifact = data.get(_ARTIFACT_KEY)
    return str(data.get(_TEXT_KEY, "")), artifact if isinstance(artifact, dict) else None
