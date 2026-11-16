"""最终答复的确定性 grounding 检查。"""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ubismart.graph.grounding import (
    answer_evidence,
    check_answer,
    grounding_note,
)


def _state(messages, *, handoff=None):  # noqa: ANN001
    return {
        "messages": messages,
        "orchestration_handoff": handoff or {},
        "stale_paths": [],
    }


def test_verified_path_from_tool_call_and_output_is_not_flagged() -> None:
    state = _state(
        [
            HumanMessage(content="看 app/a.py"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "file_read",
                        "args": {"path": "app/a.py"},
                        "id": "c1",
                    }
                ],
            ),
            ToolMessage(content="app/a.py:3 def main", tool_call_id="c1"),
        ]
    )

    assert check_answer("入口在 app/a.py:3", state) == []


def test_unknown_path_is_flagged() -> None:
    state = _state([HumanMessage(content="改功能")])

    unverified = check_answer("见 src/missing.py:12", state)

    assert unverified == ["src/missing.py:12"]
    note = grounding_note("见 src/missing.py:12", state)
    assert "未验证引用" in note
    assert "src/missing.py:12" in note


def test_user_mentioned_path_is_not_flagged() -> None:
    state = _state([HumanMessage(content="修改 app/alpha.py")])

    assert check_answer("已修改 app/alpha.py", state) == []


def test_worker_handoff_files_and_task_ids_are_evidence() -> None:
    state = _state(
        [HumanMessage(content="改功能")],
        handoff={
            "tasks": [
                {
                    "task_id": "t1",
                    "files": ["app/x.py"],
                    "sources": [],
                }
            ]
        },
    )

    assert check_answer("任务 t1 改了 app/x.py", state) == []
    assert check_answer("任务 t9 改了 app/y.py", state) == [
        "app/y.py",
        "任务 t9",
    ]


def test_test_reference_is_checked_by_path() -> None:
    state = _state(
        [
            ToolMessage(
                content="tests/test_a.py::test_ok passed",
                tool_call_id="c1",
            )
        ]
    )

    assert check_answer("tests/test_a.py::test_ok", state) == []
    assert check_answer("tests/test_b.py::test_ok", state) == [
        "tests/test_b.py::test_ok"
    ]


def test_grounding_note_is_idempotent() -> None:
    state = _state([HumanMessage(content="x")])
    answer = "见 missing.py"

    note = grounding_note(answer, state)
    assert note
    assert grounding_note(answer + note, state) == ""


def test_answer_evidence_counts_verified_and_unverified_refs() -> None:
    state = _state(
        [
            HumanMessage(content="看 app/a.py"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "file_read",
                        "args": {"path": "app/a.py"},
                        "id": "c1",
                    }
                ],
            ),
            ToolMessage(content="app/a.py:3 def main", tool_call_id="c1"),
        ]
    )

    total, unverified = answer_evidence(
        "入口在 app/a.py:3，另见 src/missing.py:12", state
    )

    assert (total, unverified) == (2, 1)


def test_answer_evidence_counts_all_unverified_refs_beyond_display_limit() -> None:
    """展示最多 5 条，但计数必须是全量。"""
    state = _state([HumanMessage(content="x")])
    answer = " ".join(f"src/missing_{i}.py" for i in range(8))

    total, unverified = answer_evidence(answer, state)

    assert (total, unverified) == (8, 8)
    assert len(check_answer(answer, state)) == 5
