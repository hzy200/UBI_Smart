"""document_pipeline 的任务图、阶段屏障与依赖上下文。"""

from __future__ import annotations

from ubismart.config import Settings
from ubismart.orchestrator.graph import validate_tasks
from ubismart.orchestrator.plan import _default_document_tasks
from ubismart.orchestrator.scheduler_run import SchedulerRun
from ubismart.orchestrator.scheduling import task_priority
from ubismart.orchestrator.workflow import rule_workflow


def _settings() -> Settings:
    """构造启用编排与报告目录的最小配置。"""
    return Settings(
        _env_file=None,
        orchestrator_enabled=True,
        orchestrator_max_tasks=8,
        report_output_dir="reports",
    )


def test_rule_selects_document_pipeline_for_uploads() -> None:
    """带上传文件且提到报告/要点时，规则引擎应选文档流水线工作流。"""
    decision = rule_workflow(
        "提炼要点并写报告",
        {"uploads": [".agent/uploads/t/a.pdf"], "file_count": 2},
        _settings(),
    )
    assert decision is not None
    assert decision.workflow == "document_pipeline"


def test_rule_selects_document_pipeline_for_document_hint() -> None:
    """即使无上传，提示词里出现 PDF/文档类线索也能触发文档流水线。"""
    decision = rule_workflow(
        "读一下这个 PDF 并总结",
        {"file_count": 2},
        _settings(),
    )
    assert decision is not None
    assert decision.workflow == "document_pipeline"


def test_pipeline_switch_disables_document_workflow() -> None:
    """总开关关闭后不能再选文档流水线（应回退到其他工作流或 None）。"""
    settings = _settings().model_copy(
        update={"document_pipeline_enabled": False}
    )
    decision = rule_workflow(
        "读一下这个 PDF 并总结",
        {"file_count": 2},
        settings,
    )
    assert decision is None or decision.workflow != "document_pipeline"


def test_default_document_tasks_are_a_staged_dag() -> None:
    """默认任务图是分阶段 DAG：读/视觉→汇总→写作→评审，且能通过校验。"""
    tasks = _default_document_tasks(
        "总结并写 Word 报告",
        {
            "uploads": [".agent/uploads/t/a.pdf"],
            "images": [".agent/uploads/t/b.png"],
        },
        _settings(),
        allow_author=True,
    )
    assert tasks is not None
    by_id = {task["id"]: task for task in tasks}
    assert by_id["doc-1"]["stage"] == 0
    assert by_id["img-1"]["stage"] == 0
    assert by_id["summary"]["stage"] == 1
    assert by_id["summary"]["depends_mode"] == "any"
    assert by_id["author"]["stage"] == 2
    assert by_id["author"]["output_format"] == "docx"
    assert by_id["review"]["stage"] == 3
    valid, degraded, errors = validate_tasks(
        tasks,
        request="x",
        max_tasks=8,
        allow_write=False,
        allow_author=True,
    )
    assert not degraded, errors
    assert {task["role"] for task in valid} >= {
        "document",
        "vision",
        "author",
        "review",
    }
    valid_by_id = {task["id"]: task for task in valid}
    assert valid_by_id["author"]["template"] == ""


def test_author_requires_write_permission() -> None:
    """无写权限时不生成 author 任务；强行塞入也会在校验阶段被判降级。"""
    tasks = _default_document_tasks(
        "写报告",
        {"uploads": [".agent/uploads/t/a.pdf"]},
        _settings(),
        allow_author=False,
    )
    assert tasks is not None
    assert all(task["role"] != "author" for task in tasks)
    author_tasks = [
        {
            "id": "author",
            "role": "author",
            "goal": "写报告",
            "write_scope": ["reports"],
            "stage": 2,
        }
    ]
    _, degraded, errors = validate_tasks(
        author_tasks,
        request="x",
        max_tasks=4,
        allow_write=False,
        allow_author=False,
    )
    assert degraded
    assert any("没有写权限" in error for error in errors)


def test_scheduler_gate_routes_cancel_and_replan() -> None:
    """调度边界的路由：取消→synthesize、重规划→plan_tasks、尚有 pending→scheduler。"""
    from ubismart.orchestrator.subgraph import _route_after_scheduler_gate

    assert _route_after_scheduler_gate({"steering_cancelled": True}) == "synthesize"
    assert _route_after_scheduler_gate({"steering_replan": True}) == "plan_tasks"
    assert _route_after_scheduler_gate(
        {"task_status": {"t1": "pending"}}
    ) == "scheduler"
    assert _route_after_scheduler_gate(
        {"task_status": {"t1": "success"}}
    ) == "synthesize"


def test_pipeline_caps_documents_and_images() -> None:
    """超量输入要按文档/图片上限裁剪，避免一个请求炸出几十个 worker。"""
    settings = _settings().model_copy(
        update={
            "orchestrator_max_tasks": 20,
            "orchestrator_document_max_docs": 2,
            "orchestrator_document_max_images": 1,
        }
    )
    tasks = _default_document_tasks(
        "总结",
        {
            "uploads": [f"doc-{index}.pdf" for index in range(5)],
            "images": [f"img-{index}.png" for index in range(5)],
        },
        settings,
        allow_author=False,
    )
    assert tasks is not None
    assert sum(1 for task in tasks if task["role"] == "document") <= 3
    assert sum(1 for task in tasks if task["role"] == "vision") == 1


def test_validate_rejects_too_many_documents() -> None:
    """校验阶段独立于生成阶段再次检查文档数上限，防止绕过生成侧裁剪。"""
    tasks = [
        {"id": f"doc-{index}", "role": "document", "goal": "读", "inputs": []}
        for index in range(3)
    ]
    _, degraded, errors = validate_tasks(
        tasks,
        request="x",
        max_tasks=10,
        max_documents=2,
        max_images=2,
    )
    assert degraded
    assert any("超过上限" in error for error in errors)


def test_document_checkpoint_boundary() -> None:
    """只有 document 角色成功完成才算文档检查点边界；vision/失败都不算。"""
    run = object.__new__(SchedulerRun)
    run.settings = _settings()
    assert run.is_document_boundary(
        {"role": "document", "status": "success"}
    ) is True
    assert run.is_document_boundary(
        {"role": "vision", "status": "success"}
    ) is False
    assert run.is_document_boundary(
        {"role": "document", "status": "failed"}
    ) is False


def test_author_tasks_allow_explicit_multi_format_but_cap_at_three() -> None:
    """显式多格式写作允许并存，但超过 3 个 author 任务即判降级。"""
    tasks = [
        {
            "id": f"author-{index}",
            "role": "author",
            "goal": "写报告",
            "write_scope": ["reports"],
            "output_path": f"reports/report-{index}.md",
            "stage": 2,
        }
        for index in range(4)
    ]
    _, degraded, errors = validate_tasks(
        tasks,
        request="x",
        max_tasks=8,
        allow_write=False,
        allow_author=True,
    )
    assert degraded
    assert any("author 任务最多 3 个" in error for error in errors)


def test_explicit_multi_format_creates_multiple_authors() -> None:
    """要求“md 和 PDF”时生成多个 author，且 review 依赖全部 author。"""
    tasks = _default_document_tasks(
        "输出 md 和 PDF 报告",
        {"uploads": ["a.md"]},
        _settings(),
        allow_author=True,
    )
    assert tasks is not None
    authors = [task for task in tasks if task["role"] == "author"]
    assert len(authors) == 2
    assert {task["output_format"] for task in authors} == {"md", "pdf"}
    review = next(task for task in tasks if task["role"] == "review")
    assert set(review["depends_on"]) == {task["id"] for task in authors}
    valid, degraded, errors = validate_tasks(
        tasks,
        request="x",
        max_tasks=8,
        allow_write=False,
        allow_author=True,
    )
    assert not degraded, errors
    assert len([task for task in valid if task["role"] == "author"]) == 2


def test_role_priority_orders_document_pipeline() -> None:
    """角色优先级须 document > vision > author > review，保证读取先于写作。"""
    assert task_priority({"role": "document"}) > task_priority({"role": "vision"})
    assert task_priority({"role": "vision"}) > task_priority({"role": "author"})
    assert task_priority({"role": "author"}) > task_priority({"role": "review"})


def test_role_concurrency_limits() -> None:
    """按角色限并发：在飞数达到上限即不可再启动该角色，其他角色不受影响。"""
    run = object.__new__(SchedulerRun)
    run.settings = _settings().model_copy(
        update={
            "orchestrator_document_concurrency": 1,
            "orchestrator_vision_concurrency": 2,
            "orchestrator_author_concurrency": 1,
        }
    )
    run.by_id = {
        "doc-1": {"id": "doc-1", "role": "document"},
        "img-1": {"id": "img-1", "role": "vision"},
    }
    run.in_flight = {"doc-1": object()}
    assert run.role_available({"role": "document"}) is False
    assert run.role_available({"role": "vision"}) is True

    run.in_flight = {"author-1": object()}
    run.by_id["author-1"] = {"id": "author-1", "role": "author"}
    assert run.role_available({"role": "author"}) is False


def test_author_is_hard_single_instance() -> None:
    """author 角色硬性单实例：配置写多大都收敛到 1，避免并发写同一份报告。"""
    run = object.__new__(SchedulerRun)
    run.settings = _settings().model_copy(
        update={"orchestrator_author_concurrency": 5}
    )
    assert run.role_limit("author") == 1


def test_role_token_budget_exhaustion() -> None:
    """按角色累计 token（输入+输出），超过该角色预算后该角色视为耗尽。"""
    run = object.__new__(SchedulerRun)
    run.settings = _settings().model_copy(
        update={"orchestrator_document_token_budget": 100}
    )
    run.results = [
        {"task_id": "doc-1", "role": "document",
         "input_tokens": 80, "output_tokens": 40}
    ]
    assert run.role_token_spent("document") == 120
    assert run.role_budget_exhausted({"role": "document"}) is True
    assert run.role_budget_exhausted({"role": "vision"}) is False


def test_stage_barrier_and_dependency_context() -> None:
    """阶段屏障：前一阶段未完成时后一阶段不可启动；依赖上下文携带摘要与来源锚点。"""
    run = object.__new__(SchedulerRun)
    run.state = {"workflow": "document_pipeline"}
    run.tasks = [
        {"id": "doc-1", "role": "document", "stage": 0},
        {"id": "summary", "role": "document", "stage": 1},
    ]
    run.status = {"doc-1": "pending", "summary": "pending"}
    run.in_flight = {}
    run.results = []
    assert run.stage_ready(run.tasks[0]) is True
    assert run.stage_ready(run.tasks[1]) is False

    run.status["doc-1"] = "success"
    assert run.stage_ready(run.tasks[1]) is True
    run.results = [
        {
            "task_id": "doc-1",
            "role": "document",
            "status": "success",
            "summary": "文档摘要",
            "findings": ["要点一"],
            "sources": [{"path": "a.pdf", "anchor": "page=1"}],
            "attempt": 1,
        }
    ]
    context = run.dependency_context({"depends_on": ["doc-1"]})
    assert context["tasks"][0]["summary"] == "文档摘要"
    assert context["tasks"][0]["sources"][0]["anchor"] == "page=1"
