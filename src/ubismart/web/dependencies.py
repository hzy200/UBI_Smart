"""Web 认证依赖；路由模块与 app 共用，避免从 create_app 反向导入。"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request

from ubismart.web.auth import AuthConfig, AuthUser


def current_user(request: Request) -> AuthUser:
    """解析当前请求的身份，并完成 PAT scope 与 CSRF 校验。

    从 `app.state.auth` 读取认证配置，避免把 token 表放进依赖闭包导致
    每个路由各自持有一份。校验顺序：认证 → 个人访问令牌最小 scope →
    Cookie 身份的 CSRF；任一失败即抛出 401/403，服务端始终是权限事实源。

    参数:
        request: FastAPI 请求对象。
    返回:
        已认证的 `AuthUser`。
    异常:
        HTTPException: 401（未认证）或 403（PAT/CSRF 不足）。
    """
    config: AuthConfig = request.app.state.auth
    user = config.user_from_request(request)
    config.authorize_pat(request, user)
    config.require_csrf(request)
    return user


UserDep = Annotated[AuthUser, Depends(current_user)]


def current_admin(user: UserDep) -> AuthUser:
    """管理员权限；静态 token/桌面默认角色不是管理员。"""
    if user.role not in {"owner", "admin"}:
        raise HTTPException(
            status_code=403,
            detail={"code": "auth.forbidden", "message": "需要管理员权限"},
        )
    return user


AdminDep = Annotated[AuthUser, Depends(current_admin)]


def current_approver(user: UserDep) -> AuthUser:
    """四眼审批人：owner/admin 可兼，approver 只负责审批队列。"""
    if user.role not in {"owner", "admin", "approver"}:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "auth.forbidden",
                "message": "需要审批权限",
            },
        )
    return user


ApproverDep = Annotated[AuthUser, Depends(current_approver)]


def current_auditor(user: UserDep) -> AuthUser:
    """审计只读角色：可看账号/用量/事件，不能写（写由中间件兜底）。"""
    if user.role not in {"owner", "admin", "auditor"}:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "auth.forbidden",
                "message": "需要审计权限",
            },
        )
    return user


AuditorDep = Annotated[AuthUser, Depends(current_auditor)]


def current_approval_reader(user: UserDep) -> AuthUser:
    """审批历史只读：审批人和审计员都能看，写操作仍归 ApproverDep。"""
    if user.role not in {"owner", "admin", "approver", "auditor"}:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "auth.forbidden",
                "message": "需要审批或审计权限",
            },
        )
    return user


ApprovalReadDep = Annotated[
    AuthUser, Depends(current_approval_reader)
]
