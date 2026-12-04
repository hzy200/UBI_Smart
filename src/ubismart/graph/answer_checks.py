"""可选语义核对与严格证据模式的公共部件（RFC-0013 P3）。

确定性 grounding 只检查 path:line / task id 是否在证据里；本模块补一层
**可选的**模型核对：最终答复中的断言是否被本轮工具结果支持。
默认关闭，只对最终答复调用一次，异常一律退化为“没有核对结果”。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field

from ubismart.llm.deepseek import with_json_output
from ubismart.protocol.messages import last_human_text, text_of
from ubismart.session.recovery import retry_async

# 单次核对最多回灌的“无证据/矛盾断言”条数，防止核对结果本身把答复撑爆。
MAX_UNSUPPORTED = 10


class AnswerSupport(BaseModel):
    """模型核对结果：区分“没有证据支持”与“与证据矛盾”的断言。"""

    score: int = Field(
        default=0,
        ge=0,
        le=100,
        description="0-100：答复被证据支持的程度；100 = 关键断言全部有据",
    )
    unsupported: list[str] = Field(default_factory=list)
    contradicted: list[str] = Field(default_factory=list)
    note: str = ""


def _request_text(state: dict[str, Any]) -> str:
    """取用户请求：优先 `request` 字段，回退最近一条人类消息。"""
    request = str(state.get("request") or "").strip()
    if request:
        return request
    return last_human_text(state.get("messages") or [])


def _evidence_header(state: dict[str, Any]) -> str:
    """用户请求 + 当前计划；核对时始终保留。"""
    parts: list[str] = []
    request = _request_text(state).strip()
    if request:
        parts.append("用户请求：\n" + request[:1_500])
    plan = [str(step) for step in (state.get("plan") or []) if str(step).strip()]
    if plan:
        listed = "\n".join(
            f"{index + 1}. {step}" for index, step in enumerate(plan)
        )
        parts.append("当前计划：\n" + listed[:1_500])
    return "\n\n".join(parts)


def _evidence_body(state: dict[str, Any]) -> str:
    """工具结果、handoff 与 worker 摘要，按出现顺序拼接。"""
    chunks: list[str] = []
    for message in state.get("messages") or []:
        if getattr(message, "type", "") != "tool":
            continue
        text = text_of(message).strip()
        if text:
            chunks.append(text)
    handoff = state.get("orchestration_handoff") or {}
    if handoff:
        chunks.append(json.dumps(handoff, ensure_ascii=False))
    worker_brief = str(state.get("worker_brief") or "").strip()
    if worker_brief:
        chunks.append(worker_brief)
    return "\n\n".join(chunks).strip()


def evidence_excerpt(state: dict[str, Any], limit: int = 6_000) -> str:
    """抽取核对用的上下文：用户请求 + 当前计划 + 工具/交接证据。

    用户请求与计划**始终保留**（核对需要判断相关性），只对工具证据做尾部
    截断；总长度受 `limit` 限制，避免再付一次长上下文。只用于核对，不进入
    用户可见答复。
    """
    header = _evidence_header(state)
    body = _evidence_body(state)
    if not header:
        return body[-limit:] if len(body) > limit else body
    if len(header) >= limit:
        return header[:limit]
    remaining = limit - len(header) - 2
    if remaining <= 0:
        return header[:limit]
    if len(body) > remaining:
        body = body[-remaining:]
    text = f"{header}\n\n{body}" if body else header
    return text[-limit:] if len(text) > limit else text


def _clean_claims(value: Any) -> list[str]:
    """过滤空项、截断单项并限制条数。"""
    items = [str(item).strip() for item in (value or [])]
    return [item[:300] for item in items if item][:MAX_UNSUPPORTED]


def judge_note(result: dict[str, Any], *, min_score: int = 0) -> str:
    """把核对结果渲染成追加到答复末尾的提示文本。

    同时渲染“缺少证据”与“与证据矛盾”两类；都为空且分数不低于
    `min_score` 时返回空串。`min_score` 由标注集校准（见
    `scripts/calibrate_answer_judge.py`），默认 0 = 只看断言列表。
    单项截断到 300 字符、每类上限 `MAX_UNSUPPORTED`，避免把核对输出原样
    塞进用户可见答复。
    """
    unsupported = _clean_claims(result.get("unsupported"))
    contradicted = _clean_claims(result.get("contradicted"))
    try:
        score = max(0, min(100, int(result.get("score") or 0)))
    except (TypeError, ValueError):
        score = 0
    low_score = min_score > 0 and score < min_score
    if not unsupported and not contradicted and not low_score:
        return ""
    lines = ["\n\n（系统提示：语义核对结果如下，请以实际代码/工具结果为准："]
    if low_score:
        lines.append(f"整体支持分数偏低：{score}/100（阈值 {min_score}）。")
    if unsupported:
        lines.append("缺少证据支持的断言：")
        lines.extend(f"- {item}" for item in unsupported)
    if contradicted:
        lines.append("与证据矛盾的断言：")
        lines.extend(f"- {item}" for item in contradicted)
    lines.append("）")
    return "\n".join(lines)


async def judge_answer(
    llm: Any,
    answer: str,
    evidence: str,
    config: RunnableConfig,
    *,
    question: str = "",
    attempts: int = 1,
    base_delay: float = 1.0,
    max_delay: float = 10.0,
    max_total_wait: float = 15.0,
) -> dict[str, Any]:
    """一次结构化核对；失败/空证据返回空字典。

    `question` 只用于判断答复是否切题，不作为事实证据；证据仍来自
    `evidence`（用户请求、计划与工具结果由 `evidence_excerpt` 组织）。
    """
    text = str(evidence or "").strip()
    if not text or not str(answer or "").strip():
        return {}
    structured = with_json_output(llm, AnswerSupport)
    prompt = (
        "你是最终答复的证据核对器。依据给定的用户请求与证据，输出：\n"
        "1) score：0-100，答复被证据支持的程度；100 = 关键断言全部有据；\n"
        "2) unsupported：列出答复中**本轮证据没有支持**、且能指认到具体"
        "事实的断言；\n"
        "3) contradicted：列出**与证据明确矛盾**的断言。\n"
        "合理的概括、常识性表述不要当成无证据；用户请求只用于判断相关性，"
        "不作为事实证据。没有问题时两个数组都为空、score 接近 100。\n\n"
        f"用户请求：\n{str(question or '').strip()}\n\n"
        f"证据：\n{text}"
    )
    outcomes = await asyncio.gather(
        retry_async(
            lambda: structured.ainvoke(
                [
                    SystemMessage(content=prompt),
                    HumanMessage(content=f"最终答复：\n{answer}"),
                ],
                config,
            ),
            attempts=max(1, int(attempts)),
            base_delay=base_delay,
            max_delay=max_delay,
            max_total_wait=max_total_wait,
            label="answer_judge",
        ),
        return_exceptions=True,
    )
    result = outcomes[0]
    if isinstance(result, BaseException):
        return {}
    if isinstance(result, AnswerSupport):
        payload = result.model_dump()
    elif isinstance(result, dict):
        payload = result
    else:
        return {}
    try:
        score = max(0, min(100, int(payload.get("score") or 0)))
    except (TypeError, ValueError):
        score = 0
    return {
        "score": score,
        "unsupported": _clean_claims(payload.get("unsupported")),
        "contradicted": _clean_claims(payload.get("contradicted")),
        "note": str(payload.get("note") or "")[:1_000],
    }
