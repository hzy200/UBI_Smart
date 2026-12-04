"""Orchestrator：独立子图 + 事件驱动任务图 + 并发 worker + fan-in。

对外只暴露稳定导入路径：任务数据契约、子图节点工厂、worker runner 与
入口条件边。真正的实现按职责拆分在 `survey/plan/scheduler/fanin/merge/
routing` 等模块，这里不做二次逻辑，只做再导出，确保 runtime 与旧调用方
不必跟随内部拆分调整 import。
"""

from ubismart.orchestrator.contracts import (
    TaskGraph,
    TaskSpec,
    WorkerResult,
    WorkflowDecision,
)
from ubismart.orchestrator.fanin import make_fan_in_node, make_synthesize_node
from ubismart.orchestrator.plan import make_plan_tasks_node
from ubismart.orchestrator.routing import route_after_select, route_entry
from ubismart.orchestrator.survey import make_survey_node
from ubismart.orchestrator.workers import WorkerRunner, make_worker_runner
from ubismart.orchestrator.workflow import make_select_workflow_node

__all__ = [
    "TaskGraph",
    "TaskSpec",
    "WorkerResult",
    "WorkerRunner",
    "WorkflowDecision",
    "make_fan_in_node",
    "make_plan_tasks_node",
    "make_select_workflow_node",
    "make_survey_node",
    "make_synthesize_node",
    "make_worker_runner",
    "route_after_select",
    "route_entry",
]
