"""请求意图与硬约束判定。"""

from __future__ import annotations

from langchain_core.messages import HumanMessage

from ubismart.graph.intent import (
    AnswerConstraints,
    constraints_met,
    is_explanation_request,
    is_qa_step,
    parse_answer_constraints,
    request_text,
)


def test_parse_paragraph_and_min_chars() -> None:
    constraints = parse_answer_constraints(
        "请用6段话解释 FastAPI 的请求生命周期，每段至少100个字。"
    )
    assert constraints.paragraphs == 6
    assert constraints.min_chars_per_paragraph == 100


def test_parse_chinese_numbers() -> None:
    assert parse_answer_constraints("用六段说明").paragraphs == 6
    assert parse_answer_constraints("分成十二段").paragraphs == 12


def test_parse_ignores_ordinal_paragraphs() -> None:
    """「第一段」「这一段」不是数量要求。"""
    constraints = parse_answer_constraints("第一段讲结论，这一段讲机制")
    assert constraints.paragraphs is None


def test_parse_min_chars_variants() -> None:
    assert (
        parse_answer_constraints("每段不少于 50 字").min_chars_per_paragraph
        == 50
    )
    assert (
        parse_answer_constraints("每段80个字符以上").min_chars_per_paragraph
        == 80
    )
    assert (
        parse_answer_constraints("每一段至少 60 字").min_chars_per_paragraph
        == 60
    )


def test_constraints_met_by_paragraph_count_and_length() -> None:
    constraints = AnswerConstraints(
        paragraphs=3, min_chars_per_paragraph=10
    )
    short = "第一段。\n\n第二段。\n\n第三段。"
    assert constraints_met(short, constraints) is False

    long = "\n\n".join(["甲" * 12, "乙" * 12, "丙" * 12])
    assert constraints_met(long, constraints) is True


def test_constraints_met_accepts_single_newline_paragraphs() -> None:
    constraints = AnswerConstraints(paragraphs=3)
    text = "第一段。\n第二段。\n第三段。"
    assert constraints_met(text, constraints) is True


def test_inactive_constraints_always_pass() -> None:
    assert constraints_met("随便", AnswerConstraints()) is True


def test_empty_answer_does_not_satisfy_min_chars() -> None:
    assert (
        constraints_met("", AnswerConstraints(min_chars_per_paragraph=10))
        is False
    )


def test_explanation_intent() -> None:
    assert is_explanation_request("解释 FastAPI 的请求生命周期")
    assert is_explanation_request("对比两种缓存策略的区别")
    assert not is_explanation_request("修复 auth 的登录 bug")


def test_request_text_prefers_state_request() -> None:
    state = {
        "request": "当前请求",
        "messages": [HumanMessage(content="历史请求"), HumanMessage(content="当前请求")],
    }
    assert request_text(state) == "当前请求"


def test_request_text_falls_back_to_last_human() -> None:
    state = {"messages": [HumanMessage(content="上一轮"), HumanMessage(content="这一轮")]}
    assert request_text(state) == "这一轮"


def test_is_qa_step() -> None:
    assert is_qa_step(
        {"plan": ["解释一下"], "plan_kinds": ["explore"], "dirty": False}
    )
    assert not is_qa_step(
        {"plan": ["改代码"], "plan_kinds": ["implement"], "dirty": False}
    )
    assert not is_qa_step(
        {"plan": ["解释"], "plan_kinds": ["explore"], "dirty": True}
    )
    assert not is_qa_step(
        {
            "plan": ["第一步", "第二步"],
            "plan_kinds": ["explore", "explore"],
            "dirty": False,
        }
    )
