"""A3 host 工作区：上下文字段与 runtime 自动注入。"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from fastapi import HTTPException

from ubismart.agent_protocol import AgentContext
from ubismart.config import Settings
from ubismart.identity.access import ACCESS_WRITE_AUTO
from ubismart.servers.agent_context import AgentRuntimeFactory


class FakeCaller:
    """宿主能力调用存根：固定返回空结果。"""
    def call(self, kind, *, workspace, payload, grant_id=""):
        """宿主能力调用桩：任何请求都返回空结果。"""
        return {}


class FakeAcceptor:
    """A2L 接受者存根：仅对 a2l-1 返回 caller。"""
    def __init__(self) -> None:
        """准备固定的 FakeCaller，供 caller_for 返回。"""
        self.caller = FakeCaller()

    def caller_for(self, a2l_id):
        """仅对 a2l-1 返回 caller，其余返回 None（模拟缺失）。"""
        return self.caller if a2l_id == "a2l-1" else None


@dataclass
class FakeRuntime:
    """runtime 构建产物占位，用于断言注入参数。"""
    pass


def _factory(tmp_path, *, profile: str = "local"):
    """用注入的 build 闭包与假 acceptor 构造 runtime 工厂，并捕获注入参数。"""
    captured = {}

    def build(settings, **kwargs):
        """记录注入参数并返回占位 runtime，供断言检查。"""
        captured.update(kwargs)
        return FakeRuntime()

    settings = Settings(
        _env_file=None,
        AGENT_AGENT_DATA_ROOT=str(tmp_path),
        AGENT_SECURITY_PROFILE=profile,
    )
    factory = AgentRuntimeFactory(
        settings, build, host_broker_acceptor=FakeAcceptor()
    )
    return factory, captured


def test_host_context_roundtrip() -> None:
    """host 上下文字段经 header 往返保持不变。"""
    context = AgentContext(
        workspace="",
        workspace_id="ws-1",
        workspace_kind="host",
        a2l_id="a2l-1",
        root_handle="h-1",
    )
    restored = AgentContext.from_header(context.to_header())
    assert restored.workspace_kind == "host"
    assert restored.a2l_id == "a2l-1"
    assert restored.root_handle == "h-1"


def test_factory_injects_host_file_access_and_write_tools(tmp_path) -> None:
    """host 工作区注入 file_access/host_fs/快照与写工具。"""
    factory, captured = _factory(tmp_path)
    context = AgentContext(
        workspace="",
        workspace_id="ws-1",
        workspace_kind="host",
        a2l_id="a2l-1",
        root_handle="h-1",
        access_mode="write_auto",
        allow_write=True,
    )
    factory.new(context)
    assert captured["workspace_kind"] == "host"
    assert captured["allow_write"] is True
    assert captured["access_mode"] == ACCESS_WRITE_AUTO
    assert captured["file_access"] is not None
    assert captured["host_fs"] is not None
    assert captured["host_snapshots"] is not None
    assert "host" in captured["execution_targets"]
    assert str(captured["workspace"]).endswith("host-workspace")


def test_factory_fails_closed_without_caller(tmp_path) -> None:
    """缺少 A2L caller 时 fail closed。"""
    factory, _ = _factory(tmp_path)
    context = AgentContext(
        workspace="",
        workspace_id="ws-1",
        workspace_kind="host",
        a2l_id="missing",
        root_handle="h-1",
    )
    try:
        factory.new(context)
    except Exception as exc:  # HTTPException
        assert "A2L" in str(exc.detail if hasattr(exc, "detail") else exc)
    else:  # pragma: no cover
        raise AssertionError("缺少 caller 时必须拒绝")


def _library_factory(tmp_path, **settings_kwargs):
    """构造不带 host acceptor 的 runtime 工厂，用于资料库根校验用例。"""
    settings = Settings(
        _env_file=None,
        AGENT_AGENT_DATA_ROOT=str(tmp_path),
        **settings_kwargs,
    )
    return AgentRuntimeFactory(settings, lambda _settings, **_kwargs: FakeRuntime())


def _library_context(tenant: str, root: str = "") -> AgentContext:
    """构造指定租户与资料库根的 sandbox 上下文。"""
    return AgentContext(
        tenant=tenant,
        workspace=f"/srv/ws/{tenant}",
        workspace_kind="sandbox",
        library_root=root,
    )


def test_library_root_is_derived_per_tenant(tmp_path) -> None:
    """资料库根按租户派生到 base/tenant。"""
    factory = _library_factory(
        tmp_path, AGENT_WEB_LIBRARY_ROOT="/srv/library"
    )
    settings = factory.tenant_settings(
        _library_context("alice"), validate_library_root=True
    )
    assert settings.library_root == "/srv/library/alice"


def test_library_root_rejects_another_tenant(tmp_path) -> None:
    """请求他人租户资料库根返回 403。"""
    factory = _library_factory(
        tmp_path, AGENT_WEB_LIBRARY_ROOT="/srv/library"
    )
    with pytest.raises(HTTPException) as caught:
        factory.tenant_settings(
            _library_context("alice", "/srv/library/bob"),
            validate_library_root=True,
        )
    assert caught.value.status_code == 403


def test_library_root_rejects_path_outside_base(tmp_path) -> None:
    """资料库根越出 base 返回 403。"""
    factory = _library_factory(
        tmp_path, AGENT_WEB_LIBRARY_ROOT="/srv/library"
    )
    with pytest.raises(HTTPException) as caught:
        factory.tenant_settings(
            _library_context("alice", "/tmp/alice"),
            validate_library_root=True,
        )
    assert caught.value.status_code == 403


def test_library_root_fails_closed_without_base_for_tenant(tmp_path) -> None:
    """未配置 base 且需校验时返回 400。"""
    factory = _library_factory(tmp_path)
    with pytest.raises(HTTPException) as caught:
        factory.tenant_settings(
            _library_context("alice"), validate_library_root=True
        )
    assert caught.value.status_code == 400


def test_library_root_accepts_default_tenant_path_without_base(tmp_path) -> None:
    """无 base 时接受默认租户路径。"""
    factory = _library_factory(tmp_path)
    settings = factory.tenant_settings(
        _library_context("alice", "/home/u/agent-library/alice"),
        validate_library_root=True,
    )
    assert settings.library_root == "/home/u/agent-library/alice"


def test_audit_dir_does_not_require_a_valid_library_root(tmp_path) -> None:
    """审计目录不因资料库配置缺失而被拒。"""
    factory = _library_factory(tmp_path)
    # 审计路径只需要 tenant 目录；没有资料库配置时不能因此拒绝。
    settings = factory.tenant_settings(_library_context("alice"))
    normalized = settings.audit_dir.replace("\\", "/")
    assert normalized.endswith("alice/audit")


def test_untrusted_profile_rejects_host_workspace(tmp_path) -> None:
    """untrusted profile 拒绝 host 工作区。"""
    factory, _ = _factory(tmp_path, profile="untrusted")
    context = AgentContext(
        workspace="",
        workspace_id="ws-1",
        workspace_kind="host",
        a2l_id="a2l-1",
        root_handle="h-1",
        access_mode="write_auto",
        allow_write=True,
    )
    try:
        factory.new(context)
    except Exception as exc:  # HTTPException
        detail = getattr(exc, "detail", str(exc))
        assert "sandbox" in str(detail)
    else:  # pragma: no cover
        raise AssertionError("untrusted 必须拒绝 host 工作区")
