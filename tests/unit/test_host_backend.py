"""A4 host 后端与 ExecutionService 的 target 路由。

验证 HostExecutionBackend 如何把读/列/stat/写映射成 A2L 的 host.* 调用，
ExecutionService 如何按 workspace_kind/target 选择宿主或沙箱后端，以及
分块大小不超帧上限、target 冲突拒绝、host 模式下只暴露只读文件工具。
"""

from __future__ import annotations

import base64

import pytest

from ubismart.config import Settings
from ubismart.execution.contracts import ExecutionError, ExecutionRequest
from ubismart.execution.host_backend import (
    HostCallError,
    HostExecutionBackend,
)
from ubismart.execution.service import ExecutionService
from ubismart.sandbox.wsl_exec import ExecResult
from ubismart.tools.registry import build_tools


class FakeCaller:
    """记录式假 A2L 调用器：按 kind 返回预置响应，并记录每次调用。"""

    def __init__(self) -> None:
        """初始化调用记录。"""
        self.calls: list[tuple[str, dict, dict, str]] = []

    def call(self, kind, *, workspace, payload, grant_id=""):
        """记录调用并按 kind 返回预置响应。"""
        self.calls.append((kind, workspace, payload, grant_id))
        if kind == "host.read_text":
            return {"text": "hello\n", "path": payload["path"]}
        if kind == "host.list_dir":
            return {"entries": [{"kind": "f", "path": "a.py"}]}
        if kind == "host.stat":
            return {"exists": True, "is_file": True, "size": 6}
        if kind == "host.read_chunk":
            data = b"hello\n"[int(payload["offset"]) :]
            return {
                "data_b64": base64.b64encode(data).decode("ascii"),
                "next": 6,
                "size": 6,
                "eof": True,
            }
        if kind == "host.write_begin":
            return {"upload_id": "u-1"}
        if kind == "host.write_chunk":
            return {"offset": len(payload.get("data_b64", ""))}
        if kind == "host.write_commit":
            return {"bytes": 1, "sha256": "x", "snapshot_id": "s-1"}
        raise HostCallError("OP_UNKNOWN", kind)


class FakeSandboxBackend:
    """记录式假沙箱后端：run 视为不应被调用，其余返回固定值。"""

    def __init__(self) -> None:
        """初始化调用记录。"""
        self.calls: list[str] = []

    def capabilities(self):
        """返回固定的后端能力描述。"""
        return {"backend": "fake-sandbox", "workspace": "/ws"}

    def run(self, command, *, cwd=None, timeout=None, capture_limit=None):
        """记录调用并拒绝执行命令。"""
        self.calls.append("run")
        raise ExecutionError("sandbox run not expected")

    def read_text(self, path, *, max_bytes):
        """记录调用并返回带沙箱前缀的文本。"""
        self.calls.append("read_text")
        return f"sandbox:{path}"

    def list_dir(self, path, *, max_depth=1, limit=200):
        """记录调用并返回空目录。"""
        self.calls.append("list_dir")
        return []

    def stat(self, path):
        """记录调用并返回存在的 stat。"""
        self.calls.append("stat")
        return {"exists": True, "path": path}

    def write_bytes(self, path, data):
        """记录调用并返回写入字节数。"""
        self.calls.append("write_bytes")
        return len(data)


def test_host_backend_maps_read_and_write_ops() -> None:
    """读/列/stat/写映射为对应 host.* 调用并带 grant；绝对路径与 run 被拒绝。"""
    caller = FakeCaller()
    backend = HostExecutionBackend(
        caller,
        workspace_id="ws-1",
        root_handle="h-1",
        grant_id="g-1",
    )
    assert backend.read_text("a.py", max_bytes=10) == "hello\n"
    assert backend.list_dir(".", limit=5) == [("f", "a.py")]
    assert backend.stat("a.py")["exists"] is True
    assert caller.calls[0][1]["kind"] == "host"
    assert caller.calls[0][3] == "g-1"

    with pytest.raises(ExecutionError):
        backend.read_text("/abs/a.py", max_bytes=10)
    assert backend.write_bytes("a.py", b"x") == 1
    with pytest.raises(ExecutionError):
        backend.run("echo x", cwd=".")


def test_service_routes_by_workspace_kind(tmp_path) -> None:
    """workspace_kind=host 时读文件走 host.stat + host.read_chunk，绝不触达沙箱。"""
    caller = FakeCaller()
    host = HostExecutionBackend(
        caller, workspace_id="ws-1", root_handle="h-1", grant_id="g-1"
    )
    sandbox = FakeSandboxBackend()
    service = ExecutionService(
        sandbox,
        "/ws",
        targets={"host": host},
        workspace_kind="host",
        journal_path=tmp_path / "receipts.jsonl",
    )
    result = service.execute(
        ExecutionRequest(
            op_id="op-host",
            kind="read_file",
            workspace_id="ws-1",
            workspace_kind="host",
            target="auto",
            grant_id="g-1",
            payload={"path": "a.py"},
        )
    )
    assert result.status == "ok"
    assert result.data["target"] == "host"
    assert result.data["content"] == "hello\n"
    assert sandbox.calls == []
    assert caller.calls[0][0] == "host.stat"
    assert any(call[0] == "host.read_chunk" for call in caller.calls)


def test_host_chunk_stays_within_frame_limit() -> None:
    """分块大小经 base64 膨胀后仍留足余量，不能超过单帧上限。"""
    from ubismart.execution.host_file_access import CHUNK_BYTES
    from ubismart.host_broker.ops import MAX_CHUNK_BYTES
    from ubismart.host_broker.protocol import MAX_FRAME_BYTES

    assert CHUNK_BYTES <= MAX_CHUNK_BYTES
    # base64 膨胀 4/3；留 1 KiB 给 JSON 包装字段。
    encoded = base64.b64encode(b"x" * CHUNK_BYTES)
    assert len(encoded) + 1024 < MAX_FRAME_BYTES


def test_service_rejects_target_kind_mismatch(tmp_path) -> None:
    """target=sandbox 与 workspace_kind=host 冲突时拒绝，不静默改道。"""
    host = HostExecutionBackend(
        FakeCaller(), workspace_id="ws-1", root_handle="h-1"
    )
    service = ExecutionService(
        FakeSandboxBackend(),
        "/ws",
        targets={"host": host},
        workspace_kind="host",
        journal_path=tmp_path / "receipts.jsonl",
    )
    result = service.execute(
        ExecutionRequest(
            op_id="op-mismatch",
            kind="read_file",
            workspace_kind="host",
            target="sandbox",
            payload={"path": "a.py"},
        )
    )
    assert result.status == "error"
    assert "TARGET_KIND_MISMATCH" in result.error


class FakeSandbox:
    """仅用于构建工具集的最小假沙箱，run 返回失败结果。"""

    def __init__(self, settings):
        """保存传入的 settings。"""
        self.settings = settings

    def run(self, command, *, cwd=None, timeout=None, capture_limit=None):
        """返回失败的执行结果，供工具集构建使用。"""
        return ExecResult(
            command=command, exit_code=1, stdout="", stderr="", duration_ms=0
        )


def test_host_mode_exposes_only_readonly_file_tools() -> None:
    """host 模式只暴露只读文件/文档/图片/报告工具，不含任何写工具。"""
    settings = Settings(_env_file=None, AGENT_WSL_WORKSPACE="/ws")
    sandbox = FakeSandbox(settings)
    tools = build_tools(
        settings,
        sandbox=sandbox,
        file_access=object(),
        host_mode=True,
    )
    assert {tool.name for tool in tools} == {
        "file_read",
        "file_list",
        "find_files",
        # 只读文档/图片能力同样走 host 文件访问；不包含写工具。
        "document_read",
        "pdf_page_image",
        "image_inspect",
        "report_check",
        "report_read",
    }


def test_service_requires_host_backend(tmp_path) -> None:
    """没有注册 host 后端却要求 host 执行时返回错误，而不是回落到沙箱。"""
    service = ExecutionService(
        FakeSandboxBackend(),
        "/ws",
        workspace_kind="sandbox",
        journal_path=tmp_path / "receipts.jsonl",
    )
    result = service.execute(
        ExecutionRequest(
            op_id="op-no-host",
            kind="read_file",
            workspace_kind="host",
            target="host",
            payload={"path": "a.py"},
        )
    )
    assert result.status == "error"
    assert "host" in result.error
