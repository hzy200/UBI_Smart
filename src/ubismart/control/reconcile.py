"""控制面启动对账。

A2 进程崩溃后，租约和幂等键可能停在“进行中”：租约等 TTL 自动失效，
幂等键会让同一请求在 TTL 内一直收到 409。这里在启动时做一次对账：

- 删除已过期的租约与幂等键（重试可以重新执行）；
- **不删**未过期的 running 幂等键（可能属于另一个实例），但把数量
  输出为 gauge，并写日志与计数器，让“卡在 running”可被观测。

只做清理与计数，不重放任何请求。
"""

from __future__ import annotations

import logging
from typing import Any

from ubismart.control.idempotency import IdempotencyStore
from ubismart.control.leases import RunLeaseStore
from ubismart.platform.observability import inc, set_gauge

_LOG = logging.getLogger(__name__)


def reconcile_runtime_state(store: Any) -> dict[str, int]:
    """对一次启动做租约/幂等对账，返回清理与活跃计数。"""
    engine = store.engine
    leases_expired = RunLeaseStore(engine).purge_expired()

    idempotency = IdempotencyStore(engine)
    stuck = idempotency.reconcile_stuck()
    idempotency_expired = int(stuck.get("removed", 0))
    running_active = int(stuck.get("running", 0))
    # 过期的 done 行随后再统一回收；这里不会误删未过期的 running。
    idempotency_purged = idempotency.purge_expired()

    set_gauge("control_idempotency_running_active", running_active)
    if leases_expired:
        inc(
            "control_reconcile_total",
            {"kind": "leases_expired"},
            leases_expired,
        )
    if idempotency_expired:
        inc(
            "control_reconcile_total",
            {"kind": "idempotency_expired"},
            idempotency_expired,
        )
    if idempotency_purged:
        inc(
            "control_reconcile_total",
            {"kind": "idempotency_purged"},
            idempotency_purged,
        )
    if leases_expired or idempotency_expired:
        _LOG.warning(
            "控制面启动对账：清理 %d 个过期租约、%d 个卡在 running 的幂等键；"
            "仍有 %d 个 running 幂等键",
            leases_expired,
            idempotency_expired,
            running_active,
        )
    return {
        "leases_expired": leases_expired,
        "idempotency_expired": idempotency_expired,
        "idempotency_purged": idempotency_purged,
        "idempotency_running": running_active,
    }
