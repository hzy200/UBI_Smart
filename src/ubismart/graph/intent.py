"""请求意图与硬约束的纯函数判定。

这些判定只读文本与状态，不做 I/O，便于在 act / respond 里复用并单独测试。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ubismart.protocol.messages import last_human_text

_EXPLANATION_HINTS = (
    "解释",
    "说明",
    "为什么",
    "原理",
    "机制",
    "对比",
    "区别",
    "差异",
    "流程",
    "生命周期",
    "工作方式",
    "如何",
    "怎么",
    "是什么",
    "介绍",
)

_PARAGRAPH_RE = re.compile(
    r"(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*段(?:话)?"
)
_MIN_CHARS_RE = re.compile(
    r"每(?:一)?段[^。；\n]{0,10}?(\d{1,4})\s*个?\s*(?:字|汉字|字符)"
)

_CN_DIGITS = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


@dataclass(frozen=True)
class AnswerConstraints:
    """用户对答案提出的硬性格式要求。"""

    paragraphs: int | None = None
    min_chars_per_paragraph: int | None = None

    @property
    def active(self) -> bool:
        """是否提出了至少一条有效约束。"""
        return bool(self.paragraphs or self.min_chars_per_paragraph)

    def describe(self) -> str:
        """把约束渲染成可注入提示的中文描述；无约束时为空串。"""
        parts = []
        if self.paragraphs:
            parts.append(f"至少 {self.paragraphs} 段")
        if self.min_chars_per_paragraph:
            parts.append(
                f"每段至少 {self.min_chars_per_paragraph} 个字符（不含空白）"
            )
        return "；".join(parts)


def _cn_number(part: str) -> int | None:
    """把阿拉伯数字或常见中文数字（含“十”进位）转成整数；无法识别返回 None。"""
    if part.isdigit():
        return int(part)
    if part == "十":
        return 10
    if "十" in part:
        tens, _, ones = part.partition("十")
        tens_value = _CN_DIGITS.get(tens, 1) if tens else 1
        ones_value = _CN_DIGITS.get(ones, 0) if ones else 0
        return tens_value * 10 + ones_value
    return _CN_DIGITS.get(part)


def parse_answer_constraints(text: str) -> AnswerConstraints:
    """从请求里提取“几段 / 每段多少字”这类硬约束。

    只识别明确的量词，避免把“第一段”“这一段”当成段落数要求。
    """
    source = str(text or "")
    paragraphs: int | None = None
    for match in _PARAGRAPH_RE.finditer(source):
        token = match.group(1)
        start = match.start(1)
        if start > 0 and source[start - 1] in {"第", "这"}:
            continue
        value = _cn_number(token)
        if value and value > 0:
            paragraphs = value if paragraphs is None else max(paragraphs, value)

    min_chars: int | None = None
    match = _MIN_CHARS_RE.search(source)
    if match:
        value = int(match.group(1))
        if value > 0:
            min_chars = value

    return AnswerConstraints(
        paragraphs=paragraphs,
        min_chars_per_paragraph=min_chars,
    )


def _paragraphs(text: str) -> list[str]:
    """按空行切段；只有没有空行分段时才回退到逐非空行。"""
    blocks = [
        block.strip()
        for block in re.split(r"\n\s*\n", str(text or "").strip())
        if block.strip()
    ]
    if len(blocks) <= 1:
        # 有些模型用单换行分段；只有在没有空行分段时才回退到逐行。
        lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
        if len(lines) > 1:
            return lines
    return blocks


def _char_count(text: str) -> int:
    """统计去空白后的字符数（与“每段多少字”约束的口径一致）。"""
    return len(re.sub(r"\s+", "", text))


def constraints_met(text: str, constraints: AnswerConstraints) -> bool:
    """硬约束是否满足。未提出约束时恒为 True。"""
    if not constraints.active:
        return True
    paragraphs = _paragraphs(text)
    if constraints.paragraphs and len(paragraphs) < constraints.paragraphs:
        return False
    if constraints.min_chars_per_paragraph:
        checked = paragraphs[: constraints.paragraphs or None]
        if not checked:
            return False
        if any(
            _char_count(paragraph) < constraints.min_chars_per_paragraph
            for paragraph in checked
        ):
            return False
    return True


def is_explanation_request(text: str) -> bool:
    """请求是否带解释性意图（含解释/对比/原理/流程等提示词）。"""
    lowered = str(text or "").lower()
    return any(hint in lowered for hint in _EXPLANATION_HINTS)


def request_text(state: Any) -> str:
    """取本轮请求文本：优先 `request` 字段，缺失时回退到最近一条人类消息。"""
    request = str(state.get("request") or "").strip()
    if request:
        return request
    return last_human_text(state.get("messages") or [])


def is_qa_step(state: Any) -> bool:
    """当前是否是一个只读问答步骤（单步、探索/未知、尚无改动）。"""
    plan = state.get("plan") or []
    if len(plan) != 1:
        return False
    if state.get("dirty") or state.get("run_dirty"):
        return False
    kinds = state.get("plan_kinds") or []
    kind = kinds[0] if kinds else ""
    return kind in {"", "explore", "unknown"}
