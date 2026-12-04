"""fan-in 的排序、预算与 artifact store。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from ubismart.config import Settings
from ubismart.orchestrator import artifacts as artifacts_module
from ubismart.orchestrator.artifacts import ArtifactStore
from ubismart.orchestrator.fanin import make_fan_in_node
from ubismart.orchestrator.nodes import make_synthesize_node


class _FakeFs:
    """记录写入的假文件系统，用来验证 artifact 落盘路径与批量写次数。"""

    def __init__(self, sandbox: Any, root: str) -> None:
        """保存根目录并初始化写入记录与批量写计数。"""
        self.root = root
        self.writes: dict[str, str] = {}
        self.write_many_calls = 0

    def write_text(self, path: str, content: str) -> int:
        """写入内存文件并返回长度。"""
        self.writes[path] = content
        return len(content)

    def write_many(self, files: dict[str, str]) -> int:
        """批量写入并统计总长度。"""
        self.write_many_calls += 1
        total = 0
        for path, content in files.items():
            self.writes[path] = content
            total += len(content)
        return total


def _settings(**overrides: Any) -> Settings:
    """构造带小上下文预算的测试配置。"""
    base = {"orchestrator_context_chars": 500}
    base.update(overrides)
    return Settings(_env_file=None, **base)


def _result(
    task_id: str,
    *,
    status: str,
    summary: str = "",
    priority: int = 0,
    depth: int = 0,
    attempt: int = 1,
) -> dict[str, Any]:
    """构造一个 explore worker 的结果记录，字段贴合真实 worker 输出。"""
    return {
        "task_id": task_id,
        "role": "explore",
        "worker_id": f"explore:{task_id}",
        "goal": task_id,
        "status": status,
        "summary": summary or status,
        "files": [],
        "findings": [],
        "attempt": attempt,
        "priority": priority,
        "depth": depth,
    }


def test_failed_tasks_are_placed_before_successes() -> None:
    """worker_context 里失败任务排在成功之前，让 planner 先看到问题。"""
    node = make_synthesize_node(_settings())
    out = asyncio.run(node(
        {
            "tasks": [],
            "task_status": {"bad": "failed", "good": "success"},
            "worker_results": [
                _result("good", status="success", summary="一切正常"),
                _result("bad", status="failed", summary="关键失败"),
            ],
        },
        None,
    ))
    context = out["worker_context"]
    assert context.index("bad") < context.index("good")


def test_head_warns_against_re_exploration() -> None:
    """汇总上下文开头提醒「不要重复探索」，避免主 agent 再跑一遍已做的调查。"""
    node = make_synthesize_node(_settings())
    out = asyncio.run(node(
        {
            "tasks": [],
            "task_status": {"t1": "success"},
            "worker_results": [
                _result("t1", status="success", summary="入口在 main.py")
            ],
        },
        None,
    ))

    assert "不要重复探索" in out["worker_context"]


def test_per_task_budget_truncates_but_keeps_every_task() -> None:
    """预算紧张时截断单个摘要，但每个任务仍在上下文里出现一次。"""
    node = make_synthesize_node(_settings(orchestrator_context_chars=600))
    results = [
        _result(f"t{i}", status="success", summary="x" * 1_000)
        for i in range(3)
    ]
    out = asyncio.run(node(
        {
            "tasks": [],
            "task_status": {f"t{i}": "success" for i in range(3)},
            "worker_results": results,
        },
        None,
    ))
    assert all(f"t{i}" in out["worker_context"] for i in range(3))
    assert "任务摘要已截断" in out["worker_context"]


def test_context_references_the_artifact_and_handoff_is_structured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有 artifact 时上下文只引用路径，handoff 里保留结构化任务与计数。"""
    fake = _FakeFs(object(), "/ws")
    monkeypatch.setattr(
        artifacts_module, "SandboxFs", lambda sandbox, root: fake
    )
    node = make_synthesize_node(
        _settings(),
        sandbox=object(),
        root="/ws",
        artifacts=True,
    )

    out = asyncio.run(node(
        {
            "tasks": [{"id": "t1", "depends_on": []}],
            "task_status": {"t1": "success"},
            "worker_results": [
                _result("t1", status="success", summary="结论"),
            ],
        },
        {"configurable": {"thread_id": "thread-1"}},
    ))

    artifact = out["orchestration_handoff"]["tasks"][0]["artifact"]
    assert artifact.startswith(".agent/artifacts/")
    assert f"完整结果：{artifact}" in out["worker_context"]
    assert out["orchestration_artifacts"][0]["artifact_id"] == artifact
    assert out["orchestration_handoff"]["tasks"][0]["task_id"] == "t1"
    assert out["orchestration_handoff"]["counts"]["completed"] == 1


def test_fan_in_truncates_a_very_long_multiline_summary() -> None:
    """超长多行摘要会被折叠截断，并标注「已省略」。"""
    node = make_synthesize_node(_settings())
    result = _result(
        "t1",
        status="success",
        summary="\n".join(f"line {index}" for index in range(30)),
    )

    out = asyncio.run(
        node(
            {
                "tasks": [{"id": "t1", "depends_on": []}],
                "task_status": {"t1": "success"},
                "worker_results": [result],
            },
            None,
        )
    )

    assert "已省略" in out["worker_context"]


def test_worker_context_marks_verified_and_summary_only() -> None:
    """有引用的结果标「已验证」，无引用的标「仅摘要」并提示引用前需核对。"""
    node = make_synthesize_node(_settings())
    verified = {
        **_result("t1", status="success", summary="有证据"),
        "citations": [{"path": "a.py", "line": 1, "note": "入口"}],
    }
    summary_only = _result("t2", status="success", summary="无证据")

    out = asyncio.run(
        node(
            {
                "tasks": [
                    {"id": "t1", "depends_on": []},
                    {"id": "t2", "depends_on": []},
                ],
                "task_status": {"t1": "success", "t2": "success"},
                "worker_results": [verified, summary_only],
            },
            None,
        )
    )

    context = out["worker_context"]
    assert "[已验证: t1, citations=1]" in context
    assert "[仅摘要: t2，需核对]" in context
    assert "引用前需核对" in context


def test_handoff_lists_unfinished_tasks_and_overlaps() -> None:
    """handoff 汇总未完成任务、按文件聚合的重叠与各状态计数。"""
    node = make_synthesize_node(_settings())

    out = asyncio.run(node(
        {
            "tasks": [
                {"id": "t1", "depends_on": []},
                {"id": "t2", "depends_on": ["t1"]},
                {"id": "t3", "depends_on": []},
            ],
            "task_status": {
                "t1": "failed",
                "t2": "pending",
                "t3": "success",
            },
            "worker_results": [
                {
                    **_result("t1", status="failed"),
                    "files": ["app/x.py"],
                },
                {
                    **_result("t3", status="success"),
                    "files": ["app/x.py"],
                },
            ],
        },
        None,
    ))

    handoff = out["orchestration_handoff"]
    assert handoff["unfinished"] == ["t2"]
    assert handoff["overlaps"]["app/x.py"] == ["t1", "t3"]
    assert handoff["counts"]["failed"] == 2
    assert handoff["tasks"][0]["status"] == "failed"


def test_artifact_store_writes_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """单个结果落成 .agent/artifacts/ 下的 JSON，路径含 task/attempt 且内容可解析。"""
    fake = _FakeFs(object(), "/ws")
    monkeypatch.setattr(
        artifacts_module, "SandboxFs", lambda sandbox, root: fake
    )
    store = ArtifactStore(object(), "/ws", "run-1")  # type: ignore[arg-type]
    rel = store.save_result({"task_id": "t1", "attempt": 2, "status": "success"})

    assert rel.startswith(".agent/artifacts/")
    assert "t1" in rel
    assert "attempt-2" in rel
    path = next(iter(fake.writes))
    payload = json.loads(fake.writes[path])
    assert payload["task_id"] == "t1"


def test_artifact_store_writes_many_in_one_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """批量保存只调用一次 write_many，但为每个结果各写一份。"""
    fake = _FakeFs(object(), "/ws")
    monkeypatch.setattr(
        artifacts_module, "SandboxFs", lambda sandbox, root: fake
    )
    store = ArtifactStore(object(), "/ws", "run-1")  # type: ignore[arg-type]

    rels = store.save_many(
        [
            {"task_id": "t1", "attempt": 1, "status": "success"},
            {"task_id": "t2", "attempt": 1, "status": "failed"},
        ]
    )

    assert len(rels) == 2
    assert all(rel.startswith(".agent/artifacts/") for rel in rels)
    assert fake.write_many_calls == 1
    assert len(fake.writes) == 2


def test_artifact_store_truncation_keeps_valid_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超过 MAX_ARTIFACT_CHARS 时截断正文，但保留合法 JSON 与 truncated 标记。"""
    fake = _FakeFs(object(), "/ws")
    monkeypatch.setattr(
        artifacts_module, "SandboxFs", lambda sandbox, root: fake
    )
    monkeypatch.setattr(artifacts_module, "MAX_ARTIFACT_CHARS", 400)
    store = ArtifactStore(object(), "/ws", "run-1")  # type: ignore[arg-type]

    rel = store.save_result(
        {
            "task_id": "t1",
            "attempt": 1,
            "status": "success",
            "summary": "x" * 5_000,
            "tool_calls": [{"name": "file_read", "args": {"path": "a"}}] * 100,
        }
    )

    assert rel
    payload = json.loads(next(iter(fake.writes.values())))
    assert payload["truncated"] is True
    assert payload["result"]["task_id"] == "t1"


class _FakeReducer:
    """假归并模型：返回固定文本或按需抛错，用来验证 reducer 开关与回退。"""

    def __init__(self, *, text: str = "压缩结果", error: Exception | None = None):
        """保存压缩文本或异常并初始化调用计数。"""
        self.text = text
        self.error = error
        self.calls = 0

    async def ainvoke(self, messages: Any, config: Any = None) -> AIMessage:
        """计数后返回压缩文本或抛出预设异常。"""
        self.calls += 1
        if self.error is not None:
            raise self.error
        return AIMessage(content=self.text)


def _failed_state() -> dict[str, Any]:
    """构造两个失败任务的聚合状态。"""
    return {
        "tasks": [
            {"id": "t1", "depends_on": []},
            {"id": "t2", "depends_on": []},
        ],
        "task_status": {"t1": "failed", "t2": "failed"},
        "worker_results": [
            _result("t1", status="failed", summary="x" * 300),
            _result("t2", status="failed", summary="y" * 300),
        ],
    }


def test_fan_in_reducer_is_used_when_there_are_failures() -> None:
    """存在失败时启用模型归并：worker_context/worker_brief 取归并文本。"""
    reducer = _FakeReducer()
    node = make_fan_in_node(
        _settings(
            orchestrator_context_chars=500,
            orchestrator_fanin_reducer=True,
        ),
        llm=reducer,  # type: ignore[arg-type]
    )

    out = asyncio.run(node(_failed_state(), None))

    assert reducer.calls == 1
    assert out["worker_context"] == "压缩结果"
    assert out["worker_brief"] == "压缩结果"
    assert "已压缩" in out["orchestrator_summary"]


def test_fan_in_reducer_failure_falls_back_to_deterministic_output() -> None:
    """归并模型报错时回退到确定性输出，保证 fan-in 仍能产出上下文。"""
    reducer = _FakeReducer(error=RuntimeError("boom"))
    node = make_fan_in_node(
        _settings(
            orchestrator_context_chars=500,
            orchestrator_fanin_reducer=True,
        ),
        llm=reducer,  # type: ignore[arg-type]
    )

    out = asyncio.run(node(_failed_state(), None))

    assert reducer.calls == 1
    assert "t1" in out["worker_context"]
    assert out["worker_context"] != "压缩结果"
