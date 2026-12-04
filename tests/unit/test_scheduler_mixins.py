"""scheduler 的五个职责 mixin 必须由 SchedulerRun 组合，防止拆分后失联。"""

from __future__ import annotations

from ubismart.orchestrator.scheduler_budget import SchedulerBudgetMixin
from ubismart.orchestrator.scheduler_dispatch import SchedulerDispatchMixin
from ubismart.orchestrator.scheduler_exec import SchedulerExecMixin
from ubismart.orchestrator.scheduler_gates import SchedulerGatesMixin
from ubismart.orchestrator.scheduler_merge import SchedulerMergeMixin
from ubismart.orchestrator.scheduler_run import SchedulerRun


def test_scheduler_run_composes_all_mixins() -> None:
    """SchedulerRun 的 MRO 包含全部五个职责 mixin。"""
    mro = SchedulerRun.__mro__
    for mixin in (
        SchedulerBudgetMixin,
        SchedulerDispatchMixin,
        SchedulerExecMixin,
        SchedulerGatesMixin,
        SchedulerMergeMixin,
    ):
        assert mixin in mro, f"{mixin.__name__} 未接入 SchedulerRun"
