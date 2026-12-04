"""管理员技能包 API：上传、审阅、四眼批准、激活、停用与软删。

鉴权分组：

- 列表/详情/版本预览：`ApprovalReadDep`（approver/auditor 可读）。
- 上传、激活、停用、软删：`AdminDep`（owner/admin）。
- 批准：`ApproverDep`；上传人不能批准自己的版本（`SkillSelfApproval` → 403）。

包字节落共享只读卷 `AGENT_SKILLS_REPO`，按 sha256 内容寻址；MySQL 只存元数据
（RFC-0012）。服务未启用时 503；领域异常经 `_http_error` 映射为稳定状态码。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import FastAPI, File, HTTPException, UploadFile
from pydantic import BaseModel, Field

from ubismart.control.skill_repo import SkillIndexError, SkillPackageError
from ubismart.control.skills import (
    SkillConflict,
    SkillNotFound,
    SkillSelfApproval,
    SkillStateError,
)
from ubismart.web.dependencies import (
    AdminDep,
    ApprovalReadDep,
    ApproverDep,
)

# 上传路径同时登记 /api 与 /api/v1：请求体中间件在 v1 重写前就要放行。
SKILL_UPLOAD_PATHS = ("/api/admin/skills", "/api/v1/admin/skills")


@dataclass(frozen=True)
class AdminSkillDeps:
    """技能路由注入依赖；`enabled=False` 或 `service=None` 时全部端点 503。"""

    service: Any
    enabled: bool
    max_package_bytes: int


class SkillApprovalRequest(BaseModel):
    """四眼批准/拒绝单个版本的请求体；`reason` 随记录留存。"""

    approved: bool
    reason: str = Field(default="", max_length=500)


class SkillActivateRequest(BaseModel):
    """激活指定版本；只有 approved 版本可激活，停用是立即生效的 kill switch。"""

    version: str = Field(min_length=1, max_length=32)


def _require(deps: AdminSkillDeps) -> Any:
    """返回技能服务；未启用或未配置技能仓库时 503（fail closed）。"""
    if not deps.enabled or deps.service is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "skills.unavailable",
                "message": (
                    "技能管理未启用或未配置 AGENT_SKILLS_REPO"
                ),
            },
        )
    return deps.service


def _http_error(exc: Exception) -> HTTPException:
    """把技能领域异常映射为 HTTP 状态码。

    包校验/参数错误 → 400；自批 → 403；不存在 → 404；状态冲突 → 409；
    索引写失败 → 500。未知异常统一 500 且不回显内部细节。
    """
    if isinstance(exc, SkillPackageError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, SkillSelfApproval):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, SkillNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (SkillConflict, SkillStateError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, SkillIndexError):
        return HTTPException(status_code=500, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail="技能操作失败")


def _call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """调用技能服务并把领域异常统一翻译成 `HTTPException`。"""
    try:
        return fn(*args, **kwargs)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一映射为 API 错误
        raise _http_error(exc) from exc


def register_admin_skill_routes(
    app: FastAPI, deps: AdminSkillDeps
) -> None:
    """把全部 `/api/admin/skills*` 路由挂到 app（鉴权见模块 docstring）。"""

    @app.get("/api/admin/skills")
    def list_skills(reader: ApprovalReadDep) -> dict[str, Any]:
        """列出技能及其版本状态（approver/auditor 可读）。"""
        service = _require(deps)
        return {"skills": _call(service.list_skills)}

    @app.get("/api/admin/skills/{skill_id}")
    def get_skill(skill_id: str, reader: ApprovalReadDep) -> dict[str, Any]:
        """返回单个技能元数据；不存在 404。"""
        service = _require(deps)
        skills = _call(service.list_skills)
        for item in skills:
            if item["skill_id"] == skill_id:
                return {"skill": item}
        raise HTTPException(status_code=404, detail="技能不存在")

    @app.get("/api/admin/skills/{skill_id}/versions/{version}")
    def preview_version(
        skill_id: str, version: str, reader: ApprovalReadDep
    ) -> dict[str, Any]:
        """预览版本内容供四眼审阅；不存在 404。"""
        service = _require(deps)
        return {"skill": _call(service.preview, skill_id, version)}

    @app.post("/api/admin/skills")
    async def upload_skill(
        admin: AdminDep,
        file: Annotated[UploadFile, File()],
    ) -> dict[str, Any]:
        """上传技能包（owner/admin）；超过上限 413，包校验失败 → 400。"""
        service = _require(deps)
        limit = max(1, int(deps.max_package_bytes))
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(
                status_code=413,
                detail=f"技能包超过上限：{limit} 字节",
            )
        result = _call(service.upload, data, admin.name)
        return {"skill": result}

    @app.post("/api/admin/skills/{skill_id}/versions/{version}/approve")
    def approve_version(
        skill_id: str,
        version: str,
        payload: SkillApprovalRequest,
        approver: ApproverDep,
    ) -> dict[str, Any]:
        """批准/拒绝版本；上传人自批返回 403，状态不符 409。"""
        service = _require(deps)
        result = _call(
            service.approve,
            skill_id,
            version,
            approver=approver.name,
            approved=bool(payload.approved),
            reason=payload.reason,
        )
        return {"skill": result}

    @app.post("/api/admin/skills/{skill_id}/activate")
    def activate_skill(
        skill_id: str,
        payload: SkillActivateRequest,
        admin: AdminDep,
    ) -> dict[str, Any]:
        """激活指定版本（owner/admin）；仅 approved 版本可激活，否则 409。"""
        service = _require(deps)
        return {
            "skill": _call(service.activate, skill_id, payload.version)
        }

    @app.post("/api/admin/skills/{skill_id}/disable")
    def disable_skill(skill_id: str, admin: AdminDep) -> dict[str, Any]:
        """停用技能（kill switch，立即生效）；不存在 404。"""
        service = _require(deps)
        return {"skill": _call(service.disable, skill_id)}

    @app.delete("/api/admin/skills/{skill_id}")
    def delete_skill(skill_id: str, admin: AdminDep) -> dict[str, Any]:
        """软删技能：保留版本与审计，不做物理清除。"""
        service = _require(deps)
        return {"skill": _call(service.soft_delete, skill_id)}
