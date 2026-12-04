"""GUI 新增接口：会话配置、模型切换、审批读取、快照/回滚、上传。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ubismart import web
from ubismart.config import Settings
from ubismart.events import ApprovalRequested, RunFinished, RunStarted
from ubismart.runtime import HistoryMessage
from ubismart.sandbox.snapshots import RestoreResult, SnapshotEntry
from ubismart.web import local_runtime
from ubismart.web import services as web_services
from ubismart.web.auth import AuthConfig
from ubismart.web.routes import providers as provider_routes
from ubismart.web.routes import workspace as workspace_routes


class FakeRuntime:
    """覆盖 GUI 所需全部方法的假运行时，避免真实图与 WSL。"""

    def __init__(self, *args, **kwargs) -> None:
        """初始化假运行时，记录构造参数、关闭状态与 steer 调用。"""
        self.kwargs = kwargs
        self.closed = False
        self.steered: list[tuple[str, str]] = []

    async def run(self, prompt: str, *, thread_id: str):
        """按 GUI 契约产出开始与结束事件，答案直接回显提示词。"""
        yield RunStarted(thread_id=thread_id)
        yield RunFinished(thread_id=thread_id, answer=prompt)

    async def resume(self, thread_id: str, decisions: dict[str, bool]):
        """模拟恢复已暂停的运行，并返回完成事件。"""
        yield RunFinished(thread_id=thread_id, answer="resumed")

    async def resume_steering(self, thread_id: str):
        """模拟继续被 steer 暂停的运行，并返回完成事件。"""
        yield RunFinished(thread_id=thread_id, answer="resumed")

    def steer(self, thread_id: str, action: str, **kwargs) -> None:
        """记录一次 steer 调用，供接口接线断言。"""
        self.steered.append((thread_id, action))

    def is_paused(self, thread_id: str) -> bool:
        """假运行时始终不在暂停态。"""
        return False

    async def pending_approvals(self, thread_id: str):
        """返回一条待审批请求，覆盖审批读取接口。"""
        return [
            ApprovalRequested(
                request_id="c1",
                tool="shell_exec",
                command="pip install x",
                level="L2 变更性",
            )
        ]

    async def history(self, thread_id: str, *, limit=None, offset=0):
        """返回一条用户历史，覆盖历史读取接口。"""
        return [HistoryMessage("user", "hi")]

    def list_snapshots(self, *, limit: int = 20):
        """返回一条快照，覆盖快照列表接口。"""
        return [SnapshotEntry("20260101T000000-a1", "a.py")]

    def diff_snapshot(self, *, path=None, snapshot_id=None) -> str:
        """返回固定 diff 文本，覆盖差异接口。"""
        return "--- a/a.py\n+++ b/a.py\n"

    def restore(self, *, path=None, snapshot_id=None):
        """返回成功的恢复结果，并回填路径与快照 id。"""
        return RestoreResult(ok=True, path=path or "", snapshot_id=snapshot_id or "")

    def restore_since(self, prefix: str, *, dry_run: bool = False):
        """返回一条成功的批量恢复结果。"""
        return [RestoreResult(ok=True, path="a.py", snapshot_id="s1")]

    def last_run_started_at(self, thread_id: str | None = None) -> str:
        """返回固定时间戳，覆盖最近运行时间接口。"""
        return "20260101T000000"

    async def checkpoints(self, thread_id: str, *, limit: int = 20):
        """返回一条 checkpoint 摘要，覆盖检查点接口。"""
        return [{"checkpoint_id": "c1", "step": 0, "preview": "hi"}]

    async def fork(self, thread_id: str, *, checkpoint_id: str = "", new_thread_id: str = ""):
        """返回派生 thread 的 id，覆盖 fork 接口。"""
        return f"{thread_id}-fork"

    async def rewind(self, thread_id: str, *, checkpoint_id: str = "", steps: int = 1):
        """返回回退后的 checkpoint id，覆盖 rewind 接口。"""
        return "c0"

    async def compact_thread(
        self,
        thread_id: str,
        *,
        keep_recent: int = 6,
        new_thread_id: str = "",
    ):
        """返回压缩后的新 thread id，覆盖压缩接口。"""
        return f"{thread_id}-compact"

    def memories(self, *, scope=None):
        """返回一条记忆，覆盖记忆列表接口。"""
        return ["项目使用 pytest"]

    def remember(self, text: str, *, thread_id="", scope="project"):
        """把写入内容原样回显，覆盖记忆写入接口。"""
        return [text]

    def forget(self, index: int, *, thread_id="", scope="project"):
        """返回空记忆列表，覆盖删除接口。"""
        return []

    def clear_memory(self, *, thread_id="", scope="project"):
        """返回空记忆列表，覆盖清空接口。"""
        return []

    def pin_memory(self, index: int, *, pinned: bool, thread_id="", scope="project"):
        """返回空记忆列表，覆盖置顶接口。"""
        return []

    def set_memory_priority(self, index: int, priority: int, *, thread_id="", scope="project"):
        """返回空记忆列表，覆盖优先级接口。"""
        return []

    def store_upload(self, filename: str, data: bytes, *, thread_id="", max_bytes=0):
        """返回符合约定的上传结果，记录文件名与字节数。"""
        return {
            "path": f"/tmp/ws/.agent/uploads/{filename}",
            "relative_path": f".agent/uploads/{filename}",
            "bytes": len(data),
        }

    async def aclose(self) -> None:
        """标记运行时已关闭，供生命周期断言。"""
        self.closed = True


@pytest.fixture
def settings(tmp_path) -> Settings:
    """Web GUI 测试用的最小配置。"""
    return Settings(
        _env_file=None,
        audit_dir=str(tmp_path / "audit"),
        checkpoint_path=":memory:",
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
    )


@pytest.fixture
def runtime(monkeypatch) -> SimpleNamespace:
    """把 AgentRuntime 替换成工厂，记录最近一次构造参数与所有实例。"""
    state = SimpleNamespace(kwargs=None, instances=[])

    def factory(*args, **kwargs):
        """记录构造参数与实例，并用假运行时替换真实 AgentRuntime。"""
        instance = FakeRuntime(*args, **kwargs)
        state.kwargs = kwargs
        state.instances.append(instance)
        return instance

    monkeypatch.setattr(local_runtime, "AgentRuntime", factory)
    return state


def test_project_endpoint_resolves_workspace_and_reports_desktop_mode(
    settings, runtime, monkeypatch
) -> None:
    """`/api/project` 探测工作区并回报桌面模式；capabilities 也带该标记。"""
    seen: list[str] = []

    def fake_probe(target: str) -> dict:
        """记录探测目标并返回固定项目信息，验证路由传参。"""
        seen.append(target)
        return {
            "workspace": target,
            "mode": "native",
            "exists": True,
            "writable": True,
            "agent_python": "/opt/agent/python",
            "agent_version": "3.12.4",
            "project": {
                "python": f"{target}/.venv/bin/python",
                "version": "3.12.4",
                "source": ".venv",
                "pytest": True,
            },
            "package_manager": "uv",
            "lockfile": "uv.lock",
            "test_command": f"{target}/.venv/bin/python -m pytest -q",
            "warnings": [],
        }

    monkeypatch.setattr(workspace_routes, "probe_project", fake_probe)
    client = TestClient(
        web.create_app(settings, desktop_mode=True)
    )
    response = client.get("/api/project", params={"workspace": "/tmp/ws"})
    assert response.status_code == 200
    data = response.json()
    assert seen == ["/tmp/ws"]
    assert data["desktop_mode"] is True
    assert data["project"]["source"] == ".venv"
    assert data["package_manager"] == "uv"

    capabilities = client.get("/api/capabilities").json()
    assert capabilities["desktop_mode"] is True


def test_session_binds_workspace_and_access_mode(settings, runtime) -> None:
    """创建会话把 workspace/access_mode 绑定到 thread，运行时按此构造。"""
    client = TestClient(web.create_app(settings))
    created = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    )
    assert created.status_code == 200
    data = created.json()
    assert data["workspace"] == "/tmp/ws"
    assert data["access_mode"] == "read_only"
    assert data["capabilities"]["read_only"] is True
    assert data["capabilities"]["server_write_enabled"] is False

    run = client.post(
        "/api/run", json={"prompt": "hi", "thread_id": data["thread_id"]}
    )
    assert run.status_code == 200
    assert runtime.kwargs["access_mode"] == "read_only"
    assert runtime.kwargs["workspace"] == "/tmp/ws"


def test_session_config_survives_app_restart(settings, runtime) -> None:
    """会话配置持久化到审计目录，重启后仍能恢复。"""
    created = TestClient(web.create_app(settings)).post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()
    thread = created["thread_id"]

    # 新 app 实例模拟进程重启；配置从租户审计目录里的 JSON 恢复。
    restarted = TestClient(web.create_app(settings))
    capabilities = restarted.get(f"/api/capabilities?thread_id={thread}").json()
    assert capabilities["workspace"] == "/tmp/ws"
    assert capabilities["access_mode"] == "read_only"


def test_legacy_session_uses_audit_workspace(settings, runtime) -> None:
    """旧会话没有配置记录时，从审计记录的 workspace 回填。"""
    from ubismart.audit import AuditLogger, AuditRecord

    AuditLogger(settings.resolved_audit_dir).write(
        AuditRecord(
            ts="2026-01-01T00:00:00+00:00",
            kind="run_start",
            thread_id="legacy",
            workspace="/tmp/legacy-ws",
            detail="旧会话",
        )
    )
    client = TestClient(web.create_app(settings))
    rows = client.get("/api/sessions").json()["sessions"]
    row = next(item for item in rows if item["thread_id"] == "legacy")
    assert row["workspace"] == "/tmp/legacy-ws"

    client.get("/api/snapshots?thread_id=legacy")
    assert runtime.kwargs["workspace"] == "/tmp/legacy-ws"


def test_created_session_is_visible_before_its_first_run(
    settings, runtime
) -> None:
    """新建会话在首次运行前就出现在会话列表里。"""
    client = TestClient(web.create_app(settings))
    created = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()
    listed = client.get("/api/sessions").json()["sessions"]
    assert any(item["thread_id"] == created["thread_id"] for item in listed)


def test_unknown_provider_is_rejected(settings, runtime) -> None:
    """指定不存在的 provider 时创建会话失败，返回 422。"""
    client = TestClient(web.create_app(settings))
    response = client.post(
        "/api/sessions",
        json={
            "workspace": "/tmp/ws",
            "access_mode": "read_only",
            "provider": "does-not-exist",
        },
    )
    assert response.status_code == 422


def test_persisted_write_mode_cannot_bypass_readonly_server(
    settings, runtime
) -> None:
    """即使会话持久化为写模式，只读服务实例仍强制降为 read_only。"""
    writer = TestClient(web.create_app(settings, allow_write=True))
    created = writer.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "write_auto"},
    ).json()
    thread = created["thread_id"]

    readonly = TestClient(web.create_app(settings, allow_write=False))
    caps = readonly.get(f"/api/capabilities?thread_id={thread}").json()
    assert caps["read_only"] is True
    assert caps["write_enabled"] is False

    readonly.post("/api/run", json={"prompt": "hi", "thread_id": thread})
    assert runtime.kwargs["access_mode"] == "read_only"


def test_write_mode_requires_server_write_flag(settings, runtime) -> None:
    """服务未开写开关时会话只能只读，写模式请求返回 403。"""
    client = TestClient(web.create_app(settings))
    denied = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "write_auto"},
    )
    assert denied.status_code == 403

    allowed_client = TestClient(web.create_app(settings, allow_write=True))
    allowed = allowed_client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "write_auto"},
    )
    assert allowed.status_code == 200
    assert allowed.json()["access_mode"] == "write_auto"


def test_model_switch_is_idle_only_and_reaches_runtime(settings, runtime) -> None:
    """切换模型后，下一次运行把 provider/model 覆盖传给运行时。"""
    client = TestClient(web.create_app(settings))
    created = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()
    thread = created["thread_id"]

    switched = client.post(
        f"/api/sessions/{thread}/model",
        json={"provider": "deepseek", "model": "deepseek-reasoner"},
    )
    assert switched.status_code == 200
    client.post("/api/run", json={"prompt": "hi", "thread_id": thread})
    assert runtime.kwargs["provider_name"] == "deepseek"
    assert runtime.kwargs["model_override"] == "deepseek-reasoner"


def test_pending_approvals_and_snapshots(settings, runtime) -> None:
    """审批读取、快照列表/diff/回滚、checkpoint 与 fork 等接口的接线。"""
    client = TestClient(web.create_app(settings))
    created = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()
    thread = created["thread_id"]

    approvals = client.get(f"/api/approvals/{thread}").json()
    assert approvals["approvals"][0]["request_id"] == "c1"

    snapshots = client.get(f"/api/snapshots?thread_id={thread}").json()
    assert snapshots["snapshots"][0]["path"] == "a.py"

    diff = client.get(f"/api/diff?thread_id={thread}&path=a.py").json()
    assert "a.py" in diff["diff"]

    restored = client.post(
        "/api/restore",
        json={"thread_id": thread, "path": "a.py", "snapshot_id": "s1"},
    ).json()
    assert restored["ok"] is True

    checkpoints = client.get(f"/api/checkpoints/{thread}").json()
    assert checkpoints["checkpoints"][0]["checkpoint_id"] == "c1"

    forked = client.post(f"/api/fork/{thread}").json()
    assert forked["thread_id"].endswith("-fork")


def test_compact_creates_a_new_session(settings, runtime) -> None:
    """压缩生成新 thread，并为其绑定相同的 workspace 配置。"""
    client = TestClient(web.create_app(settings))
    created = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()
    thread = created["thread_id"]
    response = client.post(
        f"/api/context/{thread}/compact",
        json={"keep_recent": 4},
    )
    assert response.status_code == 200
    assert response.json()["thread_id"].endswith("-compact")
    # 新会话配置已绑定，可直接继续。
    capabilities = client.get(
        f"/api/capabilities?thread_id={response.json()['thread_id']}"
    ).json()
    assert capabilities["workspace"] == "/tmp/ws"


def test_upload_goes_to_agent_uploads(settings, runtime) -> None:
    """上传落在 `.agent/uploads` 下，返回相对路径与字节数。"""
    client = TestClient(web.create_app(settings))
    created = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()
    thread = created["thread_id"]

    response = client.post(
        f"/api/sessions/{thread}/uploads",
        files=[("files", ("a.txt", b"hello", "text/plain"))],
    )
    assert response.status_code == 200
    uploaded = response.json()["uploads"][0]
    assert uploaded["relative_path"] == ".agent/uploads/a.txt"
    assert uploaded["bytes"] == 5


def test_upload_file_limit_reports_stable_code_and_details(
    settings, runtime
) -> None:
    """单文件超限返回 413，并带稳定的错误码与请求 id。"""
    settings = settings.model_copy(update={"web_max_upload_bytes": 4})
    client = TestClient(web.create_app(settings))
    thread = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()["thread_id"]

    response = client.post(
        f"/api/sessions/{thread}/uploads",
        files=[("files", ("big.txt", b"12345", "text/plain"))],
    )
    assert response.status_code == 413
    body = response.json()
    assert body["code"] == "upload.file_too_large"
    assert body["details"]["limit"] == 4
    assert body["details"]["received"] == 5
    assert body["details"]["filename"] == "big.txt"
    assert body["request_id"] == response.headers["x-request-id"]


def test_upload_file_count_limit(settings, runtime) -> None:
    """单次上传文件数超限返回 413，错误码为 too_many_files。"""
    settings = settings.model_copy(update={"web_max_upload_files": 1})
    client = TestClient(web.create_app(settings))
    thread = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()["thread_id"]

    response = client.post(
        f"/api/sessions/{thread}/uploads",
        files=[
            ("files", ("a.txt", b"a", "text/plain")),
            ("files", ("b.txt", b"b", "text/plain")),
        ],
    )
    assert response.status_code == 413
    assert response.json()["code"] == "upload.too_many_files"
    assert response.json()["details"]["limit"] == 1


def test_session_upload_is_idempotent_with_control_db(
    settings, runtime, tmp_path
) -> None:
    """同一 Idempotency-Key 重放上传返回首次结果，不同 key 则重新处理。"""
    settings = settings.model_copy(
        update={
            "control_db_url": (
                f"sqlite:///{(tmp_path / 'control.db').as_posix()}"
            ),
            "control_db_auto_create": True,
        }
    )
    client = TestClient(web.create_app(settings))
    thread = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()["thread_id"]
    url = f"/api/sessions/{thread}/uploads"

    first = client.post(
        url,
        files=[("files", ("a.txt", b"hello", "text/plain"))],
        headers={"Idempotency-Key": "upload-key-1"},
    )
    assert first.status_code == 200
    assert first.json()["uploads"][0]["relative_path"].endswith("a.txt")

    replay = client.post(
        url,
        files=[("files", ("b.txt", b"different", "text/plain"))],
        headers={"Idempotency-Key": "upload-key-1"},
    )
    assert replay.status_code == 200
    assert replay.json() == first.json()

    third = client.post(
        url,
        files=[("files", ("c.txt", b"hello", "text/plain"))],
        headers={"Idempotency-Key": "upload-key-2"},
    )
    assert third.status_code == 200
    assert third.json()["uploads"][0]["relative_path"].endswith("c.txt")


def test_health_uses_the_same_secret_store_as_runtime(
    settings, monkeypatch
) -> None:
    """健康检查与运行时共用同一密钥存储，密钥只从 store 读取。"""
    class FakeStore:
        """内存密钥存储桩，按 service 区分命名空间。"""
        data = {("coding-agent", "deepseek"): "sk-from-store"}

        def __init__(self, service: str = "coding-agent") -> None:
            """记录服务名，作为密钥命名空间。"""
            self.service = service

        def get(self, name: str) -> str:
            """按服务名与键读取密钥，缺失时返回空串。"""
            return self.data.get((self.service, name), "")

        def has(self, name: str) -> bool:
            """判断指定键是否存在。"""
            return bool(self.get(name))

        def set(self, name: str, value: str) -> None:
            """按服务名与键写入密钥。"""
            self.data[(self.service, name)] = value

        def delete(self, name: str) -> None:
            """按服务名与键删除密钥。"""
            self.data.pop((self.service, name), None)

    monkeypatch.setattr(web_services, "SecretStore", FakeStore)
    settings = settings.model_copy(update={"deepseek_api_key": ""})
    client = TestClient(web.create_app(settings))
    data = client.get("/api/health").json()
    assert data["api_key"] is True
    assert data["reachable"] is True


def test_health_reports_broken_provider_config(settings) -> None:
    """provider 配置非法时健康检查仍返回 200，但标记不可达并带错误。"""
    settings = settings.model_copy(
        update={"llm_providers": "{not-json"}
    )
    client = TestClient(web.create_app(settings))
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["reachable"] is False
    assert "ProviderConfigError" in response.json()["error"]


def test_provider_connection_probe(settings, runtime, monkeypatch) -> None:
    """连接探测走解析后的固定 IP + SNI/Host，且不读环境代理。"""
    seen: dict[str, str] = {}

    class FakeResponse:
        """仅提供 200 状态码的 HTTP 响应桩。"""
        status_code = 200

    class FakeClient:
        """httpx.AsyncClient 桩，记录 trust_env 与探测请求参数。"""
        def __init__(self, *args, **kwargs) -> None:
            """记录 trust_env 配置，验证探测禁用环境代理。"""
            seen["trust_env"] = kwargs.get("trust_env")

        async def __aenter__(self):
            """进入异步上下文时返回自身。"""
            return self

        async def __aexit__(self, *args):
            """退出异步上下文，不抑制异常。"""
            return False

        async def get(self, url, headers=None, extensions=None):
            """记录 URL、Host、SNI 与鉴权头，并返回成功响应。"""
            seen["url"] = url
            seen["auth"] = (headers or {}).get("Authorization", "")
            seen["host"] = (headers or {}).get("Host", "")
            seen["sni"] = (extensions or {}).get("sni_hostname", "")
            return FakeResponse()

    monkeypatch.setattr(
        provider_routes,
        "resolve_outbound_target",
        lambda url, **_kwargs: SimpleNamespace(
            url=url, host="api.deepseek.com", ip="203.0.113.10"
        ),
    )
    monkeypatch.setattr(provider_routes.httpx, "AsyncClient", FakeClient)
    client = TestClient(web.create_app(settings))
    response = client.post(
        "/api/providers/test", json={"name": "deepseek"}
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert seen["url"].startswith("https://203.0.113.10/")
    assert seen["url"].endswith("/models")
    assert seen["host"] == "api.deepseek.com"
    assert seen["sni"] == "api.deepseek.com"
    assert seen["auth"].startswith("Bearer ")
    assert seen["trust_env"] is False


def test_provider_connection_probe_requires_key(settings, runtime) -> None:
    """没有可用密钥时探测被拒绝，返回 422。"""
    settings = settings.model_copy(update={"deepseek_api_key": ""})
    client = TestClient(web.create_app(settings))
    response = client.post(
        "/api/providers/test", json={"name": "deepseek"}
    )
    assert response.status_code == 422


def test_multi_user_keys_are_stored_per_user(settings, runtime, monkeypatch) -> None:
    """多用户模式下密钥按 namespace 隔离，用户之间互不可见。"""
    class FakeStore:
        """按用户命名空间存密钥的内存存储桩。"""
        data: dict[tuple[str, str], str] = {}

        def __init__(self, service: str = "coding-agent") -> None:
            """记录服务名，作为密钥命名空间。"""
            self.service = service

        def get(self, name: str) -> str:
            """按服务名与键读取密钥，缺失时返回空串。"""
            return self.data.get((self.service, name), "")

        def set(self, name: str, value: str) -> None:
            """按服务名与键写入密钥。"""
            self.data[(self.service, name)] = value

        def delete(self, name: str) -> None:
            """按服务名与键删除密钥。"""
            self.data.pop((self.service, name), None)

        def has(self, name: str) -> bool:
            """判断指定键是否存在。"""
            return bool(self.get(name))

    FakeStore.data = {}
    monkeypatch.setattr(web_services, "SecretStore", FakeStore)

    settings = settings.model_copy(update={"deepseek_api_key": ""})
    auth = AuthConfig(
        tokens={"tok-a": "alice", "tok-b": "bob"},
        allow_anonymous_local=False,
    )
    client = TestClient(web.create_app(settings, auth, multi_user=True))
    headers = {"Authorization": "Bearer tok-a"}

    before = client.get("/api/providers", headers=headers).json()
    assert before["providers"][0]["has_key"] is False

    saved = client.post(
        "/api/providers/deepseek/key",
        headers=headers,
        json={"api_key": "sk-alice"},
    )
    assert saved.status_code == 200
    after = client.get("/api/providers", headers=headers).json()
    assert after["providers"][0]["has_key"] is True

    # 另一个用户看不到 alice 的 key。
    bob = client.get(
        "/api/providers", headers={"Authorization": "Bearer tok-b"}
    ).json()
    assert bob["providers"][0]["has_key"] is False


def test_upload_total_quota(settings, runtime) -> None:
    """会话累计配额耗尽后，同工作区的新会话也不能绕过。"""
    settings = settings.model_copy(
        update={"web_max_upload_total_bytes": 6}
    )
    client = TestClient(web.create_app(settings))
    created = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()
    thread = created["thread_id"]

    first = client.post(
        f"/api/sessions/{thread}/uploads",
        files=[("files", ("a.txt", b"12345", "text/plain"))],
    )
    assert first.status_code == 200
    second = client.post(
        f"/api/sessions/{thread}/uploads",
        files=[("files", ("b.txt", b"12345", "text/plain"))],
    )
    assert second.status_code == 413

    # 新建同工作区的会话也不能绕过工作区累计配额。
    other = client.post(
        "/api/sessions",
        json={"workspace": "/tmp/ws", "access_mode": "read_only"},
    ).json()["thread_id"]
    third = client.post(
        f"/api/sessions/{other}/uploads",
        files=[("files", ("c.txt", b"12345", "text/plain"))],
    )
    assert third.status_code == 413


def test_memory_endpoints(settings, runtime) -> None:
    """记忆读取与 remember 写入的接口契约。"""
    client = TestClient(web.create_app(settings))
    assert client.get("/api/memory").json()["facts"] == ["项目使用 pytest"]
    added = client.post(
        "/api/memory",
        json={"action": "remember", "text": "使用 pytest"},
    )
    assert added.status_code == 200
    assert added.json()["facts"] == ["使用 pytest"]
