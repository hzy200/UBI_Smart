"""事件驱动的动态任务图调度器。

与旧 `dispatch` 的区别：

- 旧实现一次取一批 ready 任务，`gather` 等整批结束再进入下一轮；
- 这里维护 ready 堆与 in-flight 集合，任一任务完成就立即解锁依赖方；
- 失败任务在额度内带上下文重试，额度用尽立即阻塞下游；
- worker 提议的只读任务在完成点即时校验并加入队列。

checkpoint/干预仍然通过**边界**实现，但边界本身不再停止派发：完成数达到
`orchestrator_checkpoint_every` 或 document 完成点时，scheduler 检查 steering
队列；只有存在待消费指令（pause/add/replan/cancel/...）时才停止新派发、
drain 在飞任务并返回，由 `steering_dispatch` 消费。这样既能在节点中途
`interrupt()` 时保留 worker 结果，又不会为每个边界空等整批任务。

取舍：不在每个边界返回会让 LangGraph 的节点级 checkpoint 变稀；崩溃恢复
依赖 worker journal（只读结果）与阶段控制检查点，换来宽 DAG 的吞吐。

本模块只负责**装配**节点；任务图上的纯判断（依赖是否满足、重试上下文、
失败兜底结果）在 `scheduler_plan.py`，运行态在 `scheduler_run.py` —— 这样
`orchestrator.scheduler ⇄ orchestrator.scheduler_run` 那条环就不存在了。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.runnables import RunnableConfig

from ubismart.config import Settings
from ubismart.orchestrator.workers import WorkerRunner
from ubismart.platform.concurrency import (
    ConcurrencyGovernor,
)
from ubismart.sandbox.wsl_exec import WslSandbox
from ubismart.session.steering import SteeringController

SCHEDULER = "scheduler"


def make_scheduler_node(
    *,
    worker_runner: WorkerRunner,
    settings: Settings,
    sandbox: WslSandbox | None = None,
    root: str = "",
    steering: SteeringController | None = None,
    governor: ConcurrencyGovernor | None = None,
    patch_reviewer: (
        Callable[[dict[str, Any], str, RunnableConfig | None], Any] | None
    ) = None,
    sub_runner: Any = None,
) -> Callable[[dict[str, Any], RunnableConfig], Any]:
    """装配 scheduler 节点：返回一个把状态交给 `SchedulerRun` 的协程。

    参数（全部关键字）：
        worker_runner：按任务角色分派的 worker runner。
        settings：编排相关开关与超时。
        sandbox / root：执行 git apply 与验证的工作区；缺省时合并降级。
        steering：用户干预控制器；提供时主循环会轮询取消/暂停指令。
        governor：共享并发池；缺省时按 settings 新建 worker 池。
        patch_reviewer：合并前审查器；None 表示不审查。
        sub_runner：嵌套子编排器；None 表示关闭嵌套。

    返回的节点只负责实例化运行态并调用 `run()`，不在此处做任何调度判定。
    """

    async def scheduler(
        state: dict[str, Any], config: RunnableConfig
    ) -> dict[str, Any]:
        # 延迟导入：避免模块级 `scheduler ⇄ scheduler_run` 形成循环依赖。
        """实例化 SchedulerRun 并执行本轮调度，返回状态增量。"""
        from ubismart.orchestrator.scheduler_run import SchedulerRun

        run = SchedulerRun(
            state,
            config,
            worker_runner=worker_runner,
            settings=settings,
            sandbox=sandbox,
            root=root,
            steering=steering,
            governor=governor,
            patch_reviewer=patch_reviewer,
            sub_runner=sub_runner,
        )
        return await run.run()

    return scheduler
