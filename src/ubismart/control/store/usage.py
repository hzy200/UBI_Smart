"""控制面用量与配额（记账 / 预留 / 报表）。

拆成三个 mixin 后仍以 `UsageMixin` 组合，`ControlStore` 的 MRO 不变。
"""

from __future__ import annotations

from .usage_common import _quota_row
from .usage_record import UsageRecordMixin
from .usage_report import UsageReportMixin, _usage_row
from .usage_reserve import UsageReserveMixin

__all__ = ["UsageMixin", "_quota_row", "_usage_row"]


class UsageMixin(UsageRecordMixin, UsageReserveMixin, UsageReportMixin):
    """用量记账、配额预留与报表。

    三个 mixin 的职责与顺序语义：

    - 记账（`UsageRecordMixin`）：把 `run_end` 审计按 `record_hash` 幂等累加到
      日汇总；resume 产生的同 epoch 快照按游标取差值，不重复相加。
    - 预留（`UsageReserveMixin`）：运行前原子预留额度（条件 UPDATE），运行后
      按预留 id 释放；实际用量由记账路径累加，结算**不重复记账**。
    - 报表（`UsageReportMixin`）：只读聚合日用量与配额详情，不产生副作用。
    """
