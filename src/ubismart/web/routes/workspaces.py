"""工作区注册表路由（RFC-0001）。

边界：

- tenant / owner 永远取自认证用户，不接受请求体覆盖；
- `root_path` 只用于导入类来源，仍由 `WorkspaceStore` 做白名单校验；
- 注册表未启用时返回 404，不暴露内部状态；
- 本路由只写元数据，不碰工作区文件。

ACL 只有 `read` 这一档：被授权者能看元数据与 revision，但 PATCH/DELETE/
import/upload/rollback/restore/prune 都要求 owner；非 owner 视图不回传
`root_path`/`root_handle`，避免宿主路径扩散。导入只接受允许根内、非目标祖先
的源；上传/导入的字节由 A3 校验与落盘，A2 只转发临时文件。
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import (
    FastAPI,
    File,
    Header,
    HTTPException,
    UploadFile,
)
from pydantic import BaseModel, Field

from ubismart.agent_protocol import AgentContext
from ubismart.config import Settings
from ubismart.control.idempotency import IdempotencyInFlight
from ubismart.control.workspaces import (
    WorkspaceError,
    WorkspaceNotFound,
)
from ubismart.platform.paths import PathGuardError, is_within, normalize_root
from ubismart.web.auth import AuthUser
from ubismart.web.dependencies import UserDep


class WorkspaceCreateRequest(BaseModel):
    """创建工作区请求；托管来源的 `root_path` 由服务端生成，不能手填。"""

    display_name: str = Field(min_length=1, max_length=120)
    source: Literal[
        "upload", "template", "local_import", "local_mount"
    ] = "upload"
    # 仅 local_import / local_mount 允许显式传入；托管来源由服务端生成。
    root_path: str = Field(default="", max_length=4096)
    access_mode: Literal[
        "read_only", "write_ask", "write_auto"
    ] = "read_only"
    quota_bytes: int = Field(default=0, ge=0)


class WorkspaceUpdateRequest(BaseModel):
    """更新工作区元数据（仅 owner）；字段为 None 表示不修改。"""

    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    access_mode: Literal[
        "read_only", "write_ask", "write_auto"
    ] | None = None
    quota_bytes: int | None = Field(default=None, ge=0)


class WorkspaceImportRequest(BaseModel):
    """从允许根导入本地目录；`mode` 目前只支持复制。"""

    source_path: str = Field(min_length=1, max_length=4096)
    mode: Literal["copy"] = "copy"
    max_files: int = Field(default=200_000, ge=1)
    max_bytes: int = Field(default=0, ge=0)


class WorkspaceRollbackRequest(BaseModel):
    """回滚到某个 revision；revision 必须属于该工作区。"""

    revision_id: str = Field(min_length=1, max_length=36)


class WorkspacePinRequest(BaseModel):
    """置顶/取消置顶某个 revision；置顶的归档不会被清理。"""

    pinned: bool = True


@dataclass(frozen=True)
class WorkspaceRegistryDeps:
    """工作区注册表路由依赖。

    `store` 为控制面工作区/ revision 存储（None 表示未配置数据库，写操作
    503）；`agent_client` 负责导入/上传/回滚/恢复的实际落盘；`idempotency`
    为 None 时幂等不生效。`enabled=False` 时全部端点按未启用返回 404。
    """

    rate_limit: Callable[[AuthUser], None]
    store: Any | None
    enabled: bool
    settings: Settings
    agent_client: Any | None = None
    idempotency: Any | None = None


def _require_store(deps: WorkspaceRegistryDeps) -> Any:
    """取注册表存储；未启用 404，启用但无数据库 503。"""
    if not deps.enabled:
        raise HTTPException(status_code=404, detail="工作区注册表未启用")
    if deps.store is None:
        raise HTTPException(
            status_code=503,
            detail="工作区注册表需要可用的控制面数据库",
        )
    return deps.store


def _ensure_default_host_workspace(
    deps: WorkspaceRegistryDeps,
    user: AuthUser,
    rows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """把启动时配置的本机目录登记成默认项目。

    A2L 只把 `root_handle` 给服务端，A2 必须有一条对应的元数据；
    否则前端拿不到可选的 `workspace_id`，会话只能落到启动默认目录。
    """
    settings = deps.settings
    handle = str(settings.host_root_handle or "").strip()
    workspace_id = str(settings.host_workspace_id or "").strip()
    if (
        settings.workspace_kind_default != "host"
        or not handle
        or not workspace_id
        or deps.store is None
    ):
        return None
    if any(
        str(row.get("workspace_id") or "") == workspace_id
        for row in rows
    ):
        return None
    # 已有其他本机项目时不再补建默认项：用户删掉它可以保持删除状态。
    if any(str(row.get("kind") or "") == "host" for row in rows):
        return None
    try:
        # A2L 用这个 id 在本地 roots 里查绝对路径；A2 必须沿用同一个 id，
        # 不能再生成随机 UUID，否则 host 读取会报 WORKSPACE_HANDLE_UNKNOWN。
        row = deps.store.create(
            user.name,
            user.name,
            "本机默认工作区",
            source="local_mount",
            kind="host",
            a2l_id=str(settings.host_a2l_id or "a2l-local"),
            root_handle=handle,
            access_mode="read_only",
            status="active",
            workspace_id=workspace_id,
        )
    except WorkspaceError:
        return None
    return row


def _owned(
    deps: WorkspaceRegistryDeps, user: AuthUser, workspace_id: str
) -> dict[str, Any]:
    """取 owner 视图；不存在与无权限统一 404，避免工作区枚举。"""
    store = _require_store(deps)
    try:
        row = store.get(workspace_id)
    except WorkspaceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if (
        row is None
        or row.get("tenant") != user.name
        or row.get("owner") != user.name
    ):
        # 不区分“不存在”和“别人的”，避免枚举。
        raise HTTPException(status_code=404, detail="工作区不存在")
    return row


def _readable(
    deps: WorkspaceRegistryDeps, user: AuthUser, workspace_id: str
) -> dict[str, Any]:
    """只读可见：所有者、本租户管理员/审计，或持有 read 授权的成员。

    非 owner 返回的视图不含 `root_path`/`root_handle`（由 store 层裁剪）。
    """
    store = _require_store(deps)
    row = store.get_visible(
        user.tenant, user.name, user.role, workspace_id
    )
    if row is None:
        # 与 _owned 一样不区分“不存在”和“无权”，避免枚举。
        raise HTTPException(status_code=404, detail="工作区不存在")
    return row


def _import_roots(settings: Settings) -> tuple[str, ...]:
    """解析 `workspace_mount_roots` 为规范化根列表；非法项直接跳过。"""
    found: list[str] = []
    for item in str(settings.workspace_mount_roots or "").split(","):
        text = item.strip()
        if not text:
            continue
        try:
            found.append(normalize_root(text))
        except PathGuardError:
            continue
    return tuple(found)


def _validate_import_source(
    settings: Settings, source: str, *, target: str
) -> str:
    """校验导入源：必须在允许根内，且不是目标目录自身或其祖先。

    未配置 `AGENT_WORKSPACE_MOUNT_ROOTS` 时禁止导入本地目录（默认拒绝）。
    返回规范化后的源路径。
    """
    try:
        normalized = normalize_root(str(source or "").strip())
    except PathGuardError as exc:
        raise HTTPException(
            status_code=400, detail=f"导入源路径非法：{exc}"
        ) from exc
    roots = _import_roots(settings)
    if not roots:
        raise HTTPException(
            status_code=400,
            detail="未配置 AGENT_WORKSPACE_MOUNT_ROOTS，禁止导入本地目录",
        )
    if not any(is_within(normalized, root) for root in roots):
        raise HTTPException(
            status_code=403,
            detail=f"导入源不在允许的根内：{normalized}",
        )
    if normalized == target or is_within(target, normalized):
        raise HTTPException(
            status_code=400,
            detail="导入源不能是目标目录自身或其祖先",
        )
    return normalized


def _idem_begin(
    deps: WorkspaceRegistryDeps, key: str, scope: str
) -> dict[str, Any] | None:
    """开始幂等事务；已有结果直接返回，进行中 409，非法键 400。"""
    if deps.idempotency is None or not str(key or "").strip():
        return None
    try:
        return deps.idempotency.begin(
            key,
            scope,
            ttl_s=int(deps.settings.idempotency_ttl_s or 600),
        )
    except IdempotencyInFlight as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _idem_finish(
    deps: WorkspaceRegistryDeps, key: str, response: dict[str, Any]
) -> None:
    """提交幂等结果，供同键重试命中。"""
    if deps.idempotency is not None and str(key or "").strip():
        deps.idempotency.finish(
            key,
            response,
            ttl_s=int(deps.settings.idempotency_ttl_s or 600),
        )


def _idem_abort(deps: WorkspaceRegistryDeps, key: str) -> None:
    """放弃幂等事务，允许同一键重试。"""
    if deps.idempotency is not None and str(key or "").strip():
        deps.idempotency.abort(key)


def _workspace_context(
    user: AuthUser, row: dict[str, Any]
) -> AgentContext:
    """从工作区行构造 A3 调用上下文（含 host 的 a2l/root_handle 引用）。"""
    return AgentContext(
        tenant=str(row.get("tenant") or user.name),
        user=user.name,
        workspace=str(row.get("root_path") or ""),
        workspace_id=str(row.get("workspace_id") or ""),
        workspace_kind=str(row.get("kind") or "sandbox"),
        a2l_id=str(row.get("a2l_id") or ""),
        root_handle=str(row.get("root_handle") or ""),
        access_mode=str(row.get("access_mode") or "read_only"),
        allow_write=True,
    )


async def _prune_workspace(
    deps: WorkspaceRegistryDeps,
    user: AuthUser,
    row: dict[str, Any],
) -> list[str]:
    """删除超出保留数的归档；失败只跳过，不影响主流程。"""
    store = deps.store
    client = deps.agent_client
    if store is None or client is None:
        return []
    try:
        candidates = store.revisions_to_prune(row["workspace_id"])
    except WorkspaceError:
        return []
    context = _workspace_context(user, row)
    pruned: list[str] = []
    for item in candidates:
        archive_path = str(item.get("archive_path") or "")
        if archive_path:
            try:
                await client.workspace_archive_delete(
                    context, archive_path
                )
            except Exception:  # noqa: BLE001 - 清理失败保留索引
                continue
        try:
            store.mark_revision_pruned(item["revision_id"])
        except WorkspaceError:
            continue
        pruned.append(item["revision_id"])
    return pruned


def register_workspace_registry_routes(
    app: FastAPI, deps: WorkspaceRegistryDeps
) -> None:
    """注册工作区注册表全部路由（含导入/上传任务与 revision 管理）。"""

    @app.get("/api/workspaces")
    async def list_workspaces(
        user: UserDep, include_deleted: bool = False
    ) -> dict:
        """列出当前用户可见的工作区；必要时补建默认本机工作区。"""
        deps.rate_limit(user)
        store = _require_store(deps)
        rows = store.list_visible(
            user.tenant,
            user.name,
            user.role,
            include_deleted=include_deleted,
        )
        if not include_deleted and user.role != "auditor":
            # 审计只读：GET 不应该替它补建默认工作区（隐式写）。
            default_row = _ensure_default_host_workspace(deps, user, rows)
            if default_row is not None:
                rows.insert(0, default_row)
        return {"workspaces": rows}

    @app.post("/api/workspaces")
    async def create_workspace(
        request: WorkspaceCreateRequest,
        user: UserDep,
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key")
        ] = "",
    ) -> dict:
        """创建工作区元数据；托管来源先为 provisioning，等待后续导入。

        本地导入/挂载已存在目录，直接 active；托管来源的 root_path 由服务端
        生成，请求体手填会被 400 拒绝。
        """
        deps.rate_limit(user)
        store = _require_store(deps)
        cached = _idem_begin(
            deps, idempotency_key, "workspace.create"
        )
        if cached is not None:
            return cached
        if request.source not in {"local_import", "local_mount"}:
            if request.root_path:
                raise HTTPException(
                    status_code=400,
                    detail="托管来源的 root_path 由服务端生成，不能手动指定",
                )
        # 本地导入/挂载意味着目录已经存在；托管来源等待后续导入。
        status = (
            "active"
            if request.root_path and request.source in {
                "local_import", "local_mount"
            }
            else "provisioning"
        )
        try:
            row = store.create(
                user.name,
                user.name,
                request.display_name,
                source=request.source,
                root_path=request.root_path or None,
                access_mode=request.access_mode,
                quota_bytes=request.quota_bytes,
                status=status,
            )
        except WorkspaceError as exc:
            _idem_abort(deps, idempotency_key)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _idem_finish(deps, idempotency_key, row)
        return row

    @app.post("/api/workspaces/host")
    async def register_host_workspace(user: UserDep) -> dict:
        """向 A2L 注册本机工作区并保存元数据（只存 root_handle，不存绝对路径）。"""
        deps.rate_limit(user)
        store = _require_store(deps)
        if deps.agent_client is None:
            raise HTTPException(
                status_code=503, detail="A3 未配置，无法注册本机工作区"
            )
        context = AgentContext(
            tenant=user.name,
            user=user.name,
            workspace="",
            workspace_kind="host",
            a2l_id=(
                deps.settings.host_a2l_id or "a2l-local"
            ),
            access_mode="read_only",
            allow_write=False,
        )
        try:
            info = await deps.agent_client.register_host_workspace(
                context
            )
        except Exception as exc:  # noqa: BLE001 - 边界转 HTTP
            raise HTTPException(
                status_code=503,
                detail=(
                    "本机工作区注册失败（A2L 是否在线/已启动？）："
                    f"{type(exc).__name__}: {exc}"
                ),
            ) from exc
        root_handle = str(info.get("root_handle") or "")
        workspace_id = str(info.get("workspace_id") or "").strip()
        if not root_handle:
            raise HTTPException(
                status_code=502, detail="A2L 未返回 root_handle"
            )
        if not workspace_id:
            raise HTTPException(
                status_code=502, detail="A2L 未返回 workspace_id"
            )
        existing = store.get(workspace_id)
        if existing is not None:
            if existing.get("tenant") != user.name:
                raise HTTPException(status_code=404, detail="工作区不存在")
            if existing.get("status") == "deleted":
                raise HTTPException(status_code=409, detail="工作区已删除")
            return existing
        try:
            row = store.create(
                user.name,
                user.name,
                str(info.get("display_name") or "本机工作区"),
                source="local_mount",
                kind="host",
                a2l_id=str(info.get("a2l_id") or context.a2l_id),
                root_handle=root_handle,
                access_mode="read_only",
                status="active",
                workspace_id=workspace_id,
            )
        except WorkspaceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return row

    @app.get("/api/workspaces/{workspace_id}")
    async def get_workspace(workspace_id: str, user: UserDep) -> dict:
        """返回单个工作区（owner 或 read 授权可见）。"""
        deps.rate_limit(user)
        return _readable(deps, user, workspace_id)

    @app.patch("/api/workspaces/{workspace_id}")
    async def update_workspace(
        workspace_id: str,
        request: WorkspaceUpdateRequest,
        user: UserDep,
    ) -> dict:
        """更新展示名/访问模式/配额；仅 owner，read 授权者被 404 挡住。"""
        deps.rate_limit(user)
        store = _require_store(deps)
        _owned(deps, user, workspace_id)
        try:
            return store.update(
                workspace_id,
                display_name=request.display_name,
                access_mode=request.access_mode,
                quota_bytes=request.quota_bytes,
            )
        except WorkspaceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/workspaces/{workspace_id}")
    async def delete_workspace(workspace_id: str, user: UserDep) -> dict:
        """软删工作区元数据；仅 owner。"""
        deps.rate_limit(user)
        store = _require_store(deps)
        _owned(deps, user, workspace_id)
        try:
            return store.delete(workspace_id)
        except WorkspaceError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/workspaces/{workspace_id}/imports")
    async def start_import(
        workspace_id: str,
        request: WorkspaceImportRequest,
        user: UserDep,
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key")
        ] = "",
    ) -> dict:
        """从允许根启动异步导入任务；源路径越界返回 403，状态不允许返回 409。"""
        deps.rate_limit(user)
        try:
            store = _require_store(deps)
            row = _owned(deps, user, workspace_id)
            cached = _idem_begin(
                deps, idempotency_key, "workspace.import"
            )
            if cached is not None:
                return cached
            if deps.agent_client is None:
                raise HTTPException(
                    status_code=503, detail="导入需要独立的 Agent Server"
                )
            if row.get("status") not in {
                "provisioning", "failed", "active"
            }:
                raise HTTPException(
                    status_code=409,
                    detail=f"当前状态不可导入：{row.get('status')}",
                )
            source = _validate_import_source(
                deps.settings,
                request.source_path,
                target=str(row.get("root_path") or ""),
            )
            if row.get("status") == "failed":
                store.set_status(workspace_id, "provisioning")
            context = _workspace_context(user, row)
            result = await deps.agent_client.workspace_import_start(
                context,
                source_path=source,
                mode=request.mode,
                quota_bytes=int(row.get("quota_bytes") or 0),
                max_files=request.max_files,
                max_bytes=request.max_bytes,
            )
        except HTTPException:
            _idem_abort(deps, idempotency_key)
            raise
        except Exception as exc:  # noqa: BLE001 - 代理错误统一映射
            _idem_abort(deps, idempotency_key)
            raise HTTPException(
                status_code=502,
                detail=f"Agent Server 导入启动失败：{type(exc).__name__}: {exc}",
            ) from exc
        _idem_finish(deps, idempotency_key, result)
        return result

    @app.get("/api/workspaces/{workspace_id}/imports/{job_id}")
    async def import_status(
        workspace_id: str, job_id: str, user: UserDep
    ) -> dict:
        """查询导入任务；完成时登记新 revision 并更新用量与状态。"""
        deps.rate_limit(user)
        store = _require_store(deps)
        row = _owned(deps, user, workspace_id)
        if deps.agent_client is None:
            raise HTTPException(
                status_code=503, detail="导入需要独立的 Agent Server"
            )
        context = _workspace_context(user, row)
        try:
            result = await deps.agent_client.workspace_import_status(
                context, job_id
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=502,
                detail=f"Agent Server 导入状态不可用：{type(exc).__name__}: {exc}",
            ) from exc
        if str(result.get("workspace_id") or "") != workspace_id:
            raise HTTPException(status_code=404, detail="导入任务不存在")
        status = str(result.get("status") or "")
        current = store.get(workspace_id)
        if status == "active" and current:
            revision = result.get("revision") or {}
            revision_id = str(revision.get("revision_id") or "")
            if revision_id and store.get_revision(revision_id) is None:
                store.add_revision(
                    workspace_id,
                    revision_id=revision_id,
                    source="local_import",
                    actor=user.name,
                    git_commit=str(revision.get("git_commit") or ""),
                    archive_path=str(
                        revision.get("archive_path") or ""
                    ),
                    archive_sha256=str(
                        revision.get("archive_sha256") or ""
                    ),
                    size_bytes=int(revision.get("bytes") or 0),
                    file_count=int(revision.get("files") or 0),
                    scan_status="skipped",
                    status="active",
                )
            store.set_usage(
                workspace_id,
                used_bytes=int(
                    revision.get("bytes") or result.get("bytes") or 0
                ),
                file_count=int(
                    revision.get("files") or result.get("files") or 0
                ),
            )
            if current.get("status") == "provisioning":
                store.set_status(workspace_id, "active")
            # 保留期清理必须人工确认：不再在导入完成后自动删旧 revision。
        elif status in {"failed", "cancelled"} and current:
            if current.get("status") == "provisioning":
                store.set_status(workspace_id, "failed")
        return result

    @app.delete("/api/workspaces/{workspace_id}/imports/{job_id}")
    async def cancel_import(
        workspace_id: str, job_id: str, user: UserDep
    ) -> dict:
        """取消导入任务；需独立 A3，任务不属于该工作区时 404。"""
        deps.rate_limit(user)
        _require_store(deps)
        row = _owned(deps, user, workspace_id)
        if deps.agent_client is None:
            raise HTTPException(
                status_code=503, detail="导入需要独立的 Agent Server"
            )
        context = _workspace_context(user, row)
        try:
            result = await deps.agent_client.workspace_import_cancel(
                context, job_id
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=502,
                detail=f"Agent Server 取消失败：{type(exc).__name__}: {exc}",
            ) from exc
        if str(result.get("workspace_id") or "") != workspace_id:
            raise HTTPException(status_code=404, detail="导入任务不存在")
        return result

    @app.post("/api/workspaces/{workspace_id}/uploads")
    async def start_upload(
        workspace_id: str,
        user: UserDep,
        archive: Annotated[UploadFile, File()],
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key")
        ] = "",
    ) -> dict:
        """接收项目归档并启动上传任务；归档落在临时目录、交给 A3 解包校验。

        边读边累加字节并对照 `workspace_upload_max_bytes`，超限 413；
        临时目录在 `finally` 中无条件清理。
        """
        deps.rate_limit(user)
        tmp_dir = ""
        try:
            store = _require_store(deps)
            row = _owned(deps, user, workspace_id)
            cached = _idem_begin(
                deps, idempotency_key, "workspace.upload"
            )
            if cached is not None:
                return cached
            if deps.agent_client is None:
                raise HTTPException(
                    status_code=503,
                    detail="上传需要独立的 Agent Server",
                )
            if row.get("status") not in {
                "provisioning", "failed", "active"
            }:
                raise HTTPException(
                    status_code=409,
                    detail=f"当前状态不可上传：{row.get('status')}",
                )
            tmp_dir = tempfile.mkdtemp(prefix="workspace-upload-")
            filename = os.path.basename(
                archive.filename or "upload.bin"
            )
            tmp_path = os.path.join(tmp_dir, filename)
            limit = int(
                deps.settings.workspace_upload_max_bytes or 0
            )
            total = 0
            with open(tmp_path, "wb") as output:
                while True:
                    chunk = await archive.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if limit and total > limit:
                        raise HTTPException(
                            status_code=413,
                            detail={
                                "code": "upload.archive_too_large",
                                "message": "项目归档超过上传上限",
                                "limit": limit,
                                "received": total,
                            },
                        )
                    output.write(chunk)
            if row.get("status") == "failed":
                store.set_status(workspace_id, "provisioning")
            context = _workspace_context(user, row)
            result = await deps.agent_client.workspace_upload_start(
                context,
                file_path=tmp_path,
                filename=filename,
                content_type=(
                    archive.content_type
                    or "application/octet-stream"
                ),
                quota_bytes=int(row.get("quota_bytes") or 0),
                max_files=int(
                    deps.settings.workspace_upload_max_files or 200_000
                ),
            )
        except HTTPException:
            _idem_abort(deps, idempotency_key)
            raise
        except Exception as exc:  # noqa: BLE001
            _idem_abort(deps, idempotency_key)
            raise HTTPException(
                status_code=502,
                detail=(
                    "Agent Server 上传启动失败："
                    f"{type(exc).__name__}: {exc}"
                ),
            ) from exc
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        _idem_finish(deps, idempotency_key, result)
        return result

    @app.get("/api/workspaces/{workspace_id}/uploads/{job_id}")
    async def upload_status(
        workspace_id: str, job_id: str, user: UserDep
    ) -> dict:
        """查询上传任务；完成时登记 revision、更新用量并置 active。"""
        deps.rate_limit(user)
        store = _require_store(deps)
        row = _owned(deps, user, workspace_id)
        if deps.agent_client is None:
            raise HTTPException(
                status_code=503, detail="上传需要独立的 Agent Server"
            )
        context = _workspace_context(user, row)
        try:
            result = await deps.agent_client.workspace_upload_status(
                context, job_id
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=502,
                detail=(
                    "Agent Server 上传状态不可用："
                    f"{type(exc).__name__}: {exc}"
                ),
            ) from exc
        if str(result.get("workspace_id") or "") != workspace_id:
            raise HTTPException(status_code=404, detail="上传任务不存在")
        status = str(result.get("status") or "")
        current = store.get(workspace_id)
        if status == "active" and current:
            revision = result.get("revision") or {}
            revision_id = str(revision.get("revision_id") or "")
            if revision_id and store.get_revision(revision_id) is None:
                store.add_revision(
                    workspace_id,
                    revision_id=revision_id,
                    source="upload",
                    actor=user.name,
                    git_commit=str(revision.get("git_commit") or ""),
                    archive_path=str(
                        revision.get("archive_path") or ""
                    ),
                    archive_sha256=str(
                        revision.get("archive_sha256") or ""
                    ),
                    size_bytes=int(result.get("bytes") or 0),
                    file_count=int(result.get("files") or 0),
                    scan_status=str(
                        result.get("scan_status") or "skipped"
                    ),
                    status="active",
                )
            store.set_usage(
                workspace_id,
                used_bytes=int(
                    revision.get("bytes") or result.get("bytes") or 0
                ),
                file_count=int(
                    revision.get("files") or result.get("files") or 0
                ),
            )
            if current.get("status") == "provisioning":
                store.set_status(workspace_id, "active")
            # 保留期清理必须人工确认：不再在上传完成后自动删旧 revision。
        elif status in {"failed", "cancelled"} and current:
            if current.get("status") == "provisioning":
                store.set_status(workspace_id, "failed")
        return result

    @app.delete("/api/workspaces/{workspace_id}/uploads/{job_id}")
    async def cancel_upload(
        workspace_id: str, job_id: str, user: UserDep
    ) -> dict:
        """取消上传任务；任务不属于该工作区时 404。"""
        deps.rate_limit(user)
        _require_store(deps)
        row = _owned(deps, user, workspace_id)
        if deps.agent_client is None:
            raise HTTPException(
                status_code=503, detail="上传需要独立的 Agent Server"
            )
        context = _workspace_context(user, row)
        try:
            result = await deps.agent_client.workspace_upload_cancel(
                context, job_id
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=502,
                detail=(
                    "Agent Server 上传取消失败："
                    f"{type(exc).__name__}: {exc}"
                ),
            ) from exc
        if str(result.get("workspace_id") or "") != workspace_id:
            raise HTTPException(status_code=404, detail="上传任务不存在")
        return result

    @app.get("/api/workspaces/{workspace_id}/revisions")
    async def list_revisions(
        workspace_id: str, user: UserDep, limit: int = 50
    ) -> dict:
        """列出 revision（read 授权可见）；limit 夹到 1–200。"""
        deps.rate_limit(user)
        store = _require_store(deps)
        _readable(deps, user, workspace_id)
        return {
            "revisions": store.list_revisions(
                workspace_id, limit=max(1, min(int(limit), 200))
            )
        }

    @app.post("/api/workspaces/{workspace_id}/rollback")
    async def rollback(
        workspace_id: str,
        request: WorkspaceRollbackRequest,
        user: UserDep,
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key")
        ] = "",
    ) -> dict:
        """回滚到指定 revision；回滚前先留 pre_rollback revision 以便再回退。

        要求 revision 属于本工作区、未被清理且带 git commit，否则 404/409。
        """
        deps.rate_limit(user)
        store = _require_store(deps)
        row = _owned(deps, user, workspace_id)
        if deps.agent_client is None:
            raise HTTPException(
                status_code=503, detail="回滚需要独立的 Agent Server"
            )
        revision = store.get_revision(request.revision_id)
        if (
            revision is None
            or revision["workspace_id"] != workspace_id
        ):
            raise HTTPException(status_code=404, detail="revision 不存在")
        if revision["status"] == "pruned":
            raise HTTPException(
                status_code=409, detail="归档已清理，无法回滚"
            )
        if not revision["git_commit"]:
            raise HTTPException(
                status_code=409, detail="该 revision 没有 git commit"
            )
        cached = _idem_begin(
            deps, idempotency_key, "workspace.rollback"
        )
        if cached is not None:
            return cached
        context = _workspace_context(user, row)
        try:
            result = await deps.agent_client.workspace_rollback(
                context,
                revision_id=request.revision_id,
                git_commit=revision["git_commit"],
            )
        except HTTPException:
            _idem_abort(deps, idempotency_key)
            raise
        except Exception as exc:  # noqa: BLE001
            _idem_abort(deps, idempotency_key)
            raise HTTPException(
                status_code=502,
                detail=f"Agent Server 回滚失败：{type(exc).__name__}: {exc}",
            ) from exc
        pre = result.get("pre_rollback") or {}
        pre_id = str(pre.get("revision_id") or "")
        if pre_id and store.get_revision(pre_id) is None:
            store.add_revision(
                workspace_id,
                revision_id=pre_id,
                source="rollback",
                actor=user.name,
                git_commit=str(pre.get("git_commit") or ""),
                archive_path=str(pre.get("archive_path") or ""),
                archive_sha256=str(pre.get("archive_sha256") or ""),
                size_bytes=int(pre.get("bytes") or 0),
                file_count=int(pre.get("files") or 0),
                scan_status="skipped",
                status="superseded",
            )
        store.activate_revision(workspace_id, request.revision_id)
        store.set_usage(
            workspace_id,
            used_bytes=int(result.get("bytes") or 0),
            file_count=int(result.get("files") or 0),
        )
        _idem_finish(deps, idempotency_key, result)
        return result

    @app.post(
        "/api/workspaces/{workspace_id}/revisions/{revision_id}/restore"
    )
    async def restore_revision(
        workspace_id: str,
        revision_id: str,
        user: UserDep,
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key")
        ] = "",
    ) -> dict:
        """从归档恢复 revision；要求归档在、sha256 可校验、带 git commit。

        恢复前同样先留 pre_restore revision，替换采用“备份 + 原子 rename”。
        """
        deps.rate_limit(user)
        store = _require_store(deps)
        row = _owned(deps, user, workspace_id)
        if deps.agent_client is None:
            raise HTTPException(
                status_code=503, detail="恢复需要独立的 Agent Server"
            )
        revision = store.get_revision(revision_id)
        if (
            revision is None
            or revision["workspace_id"] != workspace_id
        ):
            raise HTTPException(status_code=404, detail="revision 不存在")
        if revision["status"] == "pruned":
            raise HTTPException(
                status_code=409, detail="归档已清理，无法恢复"
            )
        if not revision["archive_path"]:
            raise HTTPException(
                status_code=409, detail="该 revision 没有归档文件"
            )
        cached = _idem_begin(
            deps, idempotency_key, "workspace.restore"
        )
        if cached is not None:
            return cached
        context = _workspace_context(user, row)
        try:
            result = await deps.agent_client.workspace_restore(
                context,
                revision_id=revision_id,
                archive_path=revision["archive_path"],
                archive_sha256=revision["archive_sha256"],
                git_commit=revision["git_commit"],
            )
        except HTTPException:
            _idem_abort(deps, idempotency_key)
            raise
        except Exception as exc:  # noqa: BLE001
            _idem_abort(deps, idempotency_key)
            raise HTTPException(
                status_code=502,
                detail=(
                    "Agent Server 恢复失败："
                    f"{type(exc).__name__}: {exc}"
                ),
            ) from exc
        pre = result.get("pre_restore") or {}
        pre_id = str(pre.get("revision_id") or "")
        if pre_id and store.get_revision(pre_id) is None:
            store.add_revision(
                workspace_id,
                revision_id=pre_id,
                source="restore",
                actor=user.name,
                git_commit=str(pre.get("git_commit") or ""),
                archive_path=str(pre.get("archive_path") or ""),
                archive_sha256=str(pre.get("archive_sha256") or ""),
                size_bytes=int(pre.get("bytes") or 0),
                file_count=int(pre.get("files") or 0),
                scan_status="skipped",
                status="superseded",
            )
        store.activate_revision(workspace_id, revision_id)
        store.set_usage(
            workspace_id,
            used_bytes=int(result.get("bytes") or 0),
            file_count=int(result.get("files") or 0),
        )
        _idem_finish(deps, idempotency_key, result)
        return result

    @app.post("/api/workspaces/{workspace_id}/revisions/prune")
    async def prune_revisions(workspace_id: str, user: UserDep) -> dict:
        """按保留数清理超出部分的归档；只有 owner 可触发。"""
        deps.rate_limit(user)
        _require_store(deps)
        row = _owned(deps, user, workspace_id)
        if deps.agent_client is None:
            raise HTTPException(
                status_code=503, detail="清理归档需要独立的 Agent Server"
            )
        pruned = await _prune_workspace(deps, user, row)
        return {"pruned": pruned}

    @app.post(
        "/api/workspaces/{workspace_id}/revisions/{revision_id}/pin"
    )
    async def pin_revision(
        workspace_id: str,
        revision_id: str,
        request: WorkspacePinRequest,
        user: UserDep,
    ) -> dict:
        """置顶/取消置顶 revision；置顶项不会被 prune 清理。"""
        deps.rate_limit(user)
        store = _require_store(deps)
        _owned(deps, user, workspace_id)
        revision = store.get_revision(revision_id)
        if (
            revision is None
            or revision["workspace_id"] != workspace_id
        ):
            raise HTTPException(status_code=404, detail="revision 不存在")
        return store.set_revision_pinned(
            revision_id, request.pinned
        )
