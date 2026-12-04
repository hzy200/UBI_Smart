"""M4：恢复中心返回真实待审批数量。

写入一条「运行中被打断」的审计记录，再通过 /v1/recovery 查询恢复项，
验证状态、可恢复标记以及从 runtime 取得的待审批数。"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ubismart.agent_protocol import AgentContext
from ubismart.audit import AuditLogger, AuditRecord
from ubismart.audit.logger import now_iso
from ubismart.servers.agent_server_routes.state import (
    StateDeps,
    register_state_routes,
)


class _Runtime:
    """假 runtime：固定返回两条待审批。"""

    async def pending_approvals(self, thread_id: str):
        """固定返回两条待审批。"""
        return [{"call_id": "c1"}, {"call_id": "c2"}]


async def _close(_runtime) -> None:
    """关闭 runtime 的空实现。"""
    return None


def _app(tmp_path) -> TestClient:
    """构造带一条打断审计记录的恢复中心应用。"""
    audit_dir = tmp_path / "audit"
    logger = AuditLogger(audit_dir)
    logger.write(
        AuditRecord(
            ts=now_iso(),
            kind="run_start",
            thread_id="t1",
            workspace="/tmp/ws",
            detail="interrupted task",
        )
    )
    app = FastAPI()
    register_state_routes(
        app,
        StateDeps(
            context=lambda _request: AgentContext(
                tenant="local", workspace="/tmp/ws"
            ),
            new_runtime=lambda _context: _Runtime(),
            close_runtime=_close,
            reject_active=lambda *_a: None,
            audit_dir=lambda _context: audit_dir,
            states={},
        ),
    )
    return TestClient(app)


def test_recovery_counts_pending_approvals(tmp_path) -> None:
    """恢复项标记为 interrupted/可恢复，并带上真实的待审批数量 2。"""
    response = _app(tmp_path).get("/v1/recovery")
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["thread_id"] == "t1"
    assert items[0]["status"] == "interrupted"
    assert items[0]["recoverable"] is True
    assert items[0]["approvals"] == 2
