"""最终答复的确定性 grounding 检查。

检查答复里引用的文件路径/测试/任务号能否在会话证据中找到出处；
找不到的记为「未验证引用」，用于在最终答复上追加提示而非直接判错。
"""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ubismart.graph.grounding import (
    answer_evidence,
    check_answer,
    grounding_note,
)


def _state(messages, *, handoff=None):  # noqa: ANN001
    """构造只含消息、交接与 stale_paths 的最小图状态。"""
    return {
        "messages": messages,
        "orchestration_handoff": handoff or {},
        "stale_paths": [],
    }


def test_verified_path_from_tool_call_and_output_is_not_flagged() -> None:
    """工具调用参数与输出里出现过的路径，视为已验证引用，不告警。"""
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
    """会话里从未出现的路径被标为未验证，提示文案带上该路径。"""
    state = _state([HumanMessage(content="改功能")])

    unverified = check_answer("见 src/missing.py:12", state)

    assert unverified == ["src/missing.py:12"]
    note = grounding_note("见 src/missing.py:12", state)
    assert "未验证引用" in note
    assert "src/missing.py:12" in note


def test_user_mentioned_path_is_not_flagged() -> None:
    """用户自己在消息里提到的路径也算证据，不应被误判。"""
    state = _state([HumanMessage(content="修改 app/alpha.py")])

    assert check_answer("已修改 app/alpha.py", state) == []


def test_worker_handoff_files_and_task_ids_are_evidence() -> None:
    """编排交接里的任务号与文件属于证据；不存在的任务或文件会被点名。"""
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
    """测试节点 id 按其中的文件路径核对证据，命中则放行。"""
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
    """已追加过的提示不再重复追加，避免同一答复堆叠多份相同告警。"""
    state = _state([HumanMessage(content="x")])
    answer = "见 missing.py"

    note = grounding_note(answer, state)
    assert note
    assert grounding_note(answer + note, state) == ""


def test_answer_evidence_counts_verified_and_unverified_refs() -> None:
    """总引用数与未验证数分别统计，已验证的那条不计入未验证。"""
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
