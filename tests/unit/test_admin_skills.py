"""管理员技能包：权限矩阵、四眼审批与原子激活（RFC-0012 P1）。"""

from __future__ import annotations

import base64
import io
import json
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from ubismart.config import Settings
from ubismart.control.accounts import UserStore
from ubismart.control.store import ControlStore
from ubismart.web import app as web_app

MASTER = base64.b64encode(b"k" * 32).decode("ascii")


def _settings(tmp_path: Path, *, enabled: bool = True) -> Settings:
    """构造启用账户与四眼审批的隔离 Settings。"""
    return Settings(
        _env_file=None,
        deepseek_api_key="sk-test",
        wsl_workspace="/tmp/ws",
        web_data_root=str(tmp_path / "web-data"),
        web_auth_tokens="",
        web_allow_anonymous_local=False,
        control_db_url=f"sqlite:///{tmp_path / 'control.db'}",
        control_db_auto_create=True,
        web_accounts_enabled=True,
        web_accounts_require_mysql=False,
        web_account_tenant="default",
        secret_master_key=MASTER,
        skills_enabled=enabled,
        skills_repo=str(tmp_path / "skills"),
        skills_require_four_eyes=True,
    )


def _seed(settings: Settings) -> None:
    """向控制库写入 owner/approver/member 三个账户。"""
    store = ControlStore(settings.control_db_url)
    try:
        users = UserStore(store.engine, tenant="default")
        users.create("admin", "password-123", role="owner")
        users.create("reviewer", "password-123", role="approver")
        users.create("member", "password-123", role="member")
    finally:
        store.close()


def _login(client: TestClient, username: str) -> str:
    """登录指定用户并返回 CSRF token。"""
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": "password-123"},
    )
    assert response.status_code == 200, response.text
    return response.json()["csrf_token"]


def _client(app, username: str) -> tuple[TestClient, str]:
    """创建 TestClient 并登录，返回客户端与 CSRF token。"""
    client = TestClient(app)
    return client, _login(client, username)


def _package(
    *,
    version: str = "1",
    name: str = "pdf-report",
    extra: dict[str, str] | None = None,
) -> bytes:
    """构造符合规范的技能 zip 包，可附加额外文件。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "SKILL.md",
            "---\n"
            f"name: {name}\n"
            "description: 生成 PDF 报告\n"
            "when_to_use: 用户要求导出 PDF 时\n"
            f"version: {version}\n"
            "---\n"
            "# 工作流\n先读取数据，再导出。\n",
        )
        for path, content in (extra or {}).items():
            archive.writestr(path, content)
    return buffer.getvalue()


def _upload(client: TestClient, csrf: str, data: bytes):
    """带 CSRF 上传技能包 zip。"""
    return client.post(
        "/api/admin/skills",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("skill.zip", data, "application/zip")},
    )


def test_four_eyes_upload_approve_activate_and_disable(tmp_path) -> None:
    """四眼流程：上传→审批→激活→停用，并钉住自批、未批先激活、成员越权。"""
    settings = _settings(tmp_path)
    _seed(settings)
    app = web_app.create_app(settings)

    admin, admin_csrf = _client(app, "admin")
    reviewer, reviewer_csrf = _client(app, "reviewer")
    member, _member_csrf = _client(app, "member")

    uploaded = _upload(admin, admin_csrf, _package())
    assert uploaded.status_code == 200, uploaded.text
    skill = uploaded.json()["skill"]
    assert skill["approval_status"] == "pending"
    assert skill["version"] == "1"

    # 审批人需要能读列表与预览待批版本，才能做四眼审阅。
    assert reviewer.get("/api/admin/skills").status_code == 200
    pending_preview = reviewer.get(
        "/api/admin/skills/pdf-report/versions/1"
    )
    assert pending_preview.status_code == 200
    assert "工作流" in pending_preview.json()["skill"]["skill_md"]

    # 上传者不能批准自己的版本。
    self_approval = admin.post(
        "/api/admin/skills/pdf-report/versions/1/approve",
        headers={"X-CSRF-Token": admin_csrf},
        json={"approved": True, "reason": "self"},
    )
    assert self_approval.status_code == 403

    # 未批准版本不能激活。
    blocked = admin.post(
        "/api/admin/skills/pdf-report/activate",
        headers={"X-CSRF-Token": admin_csrf},
        json={"version": "1"},
    )
    assert blocked.status_code == 409

    approved = reviewer.post(
        "/api/admin/skills/pdf-report/versions/1/approve",
        headers={"X-CSRF-Token": reviewer_csrf},
        json={"approved": True, "reason": "reviewed"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["skill"]["approval_status"] == "approved"

    activated = admin.post(
        "/api/admin/skills/pdf-report/activate",
        headers={"X-CSRF-Token": admin_csrf},
        json={"version": "1"},
    )
    assert activated.status_code == 200, activated.text
    index = json.loads(
        (tmp_path / "skills" / "index.json").read_text(encoding="utf-8")
    )
    assert index["skills"]["pdf-report"]["sha256"]
    assert index["skills"]["pdf-report"]["version"] == "1"

    listing = admin.get("/api/admin/skills").json()["skills"]
    assert listing[0]["status"] == "active"
    assert listing[0]["current_version"] == "1"
    assert listing[0]["versions"][0]["state"] == "active"

    preview = admin.get(
        "/api/admin/skills/pdf-report/versions/1"
    )
    assert preview.status_code == 200
    assert "工作流" in preview.json()["skill"]["skill_md"]

    # 普通成员不能读管理面。
    assert member.get("/api/admin/skills").status_code == 403

    disabled = admin.post(
        "/api/admin/skills/pdf-report/disable",
        headers={"X-CSRF-Token": admin_csrf},
    )
    assert disabled.status_code == 200
    assert json.loads(
        (tmp_path / "skills" / "index.json").read_text(encoding="utf-8")
    )["skills"] == {}


def test_soft_delete_keeps_versions_and_index_is_empty(tmp_path) -> None:
    """软删除：索引清空、状态标记 deleted，但历史版本仍可查。"""
    settings = _settings(tmp_path)
    _seed(settings)
    app = web_app.create_app(settings)
    admin, csrf = _client(app, "admin")
    reviewer, reviewer_csrf = _client(app, "reviewer")

    assert _upload(admin, csrf, _package()).status_code == 200
    assert reviewer.post(
        "/api/admin/skills/pdf-report/versions/1/approve",
        headers={"X-CSRF-Token": reviewer_csrf},
        json={"approved": True},
    ).status_code == 200
    assert admin.post(
        "/api/admin/skills/pdf-report/activate",
        headers={"X-CSRF-Token": csrf},
        json={"version": "1"},
    ).status_code == 200

    deleted = admin.delete(
        "/api/admin/skills/pdf-report",
        headers={"X-CSRF-Token": csrf},
    )
    assert deleted.status_code == 200
    assert deleted.json()["skill"]["status"] == "deleted"
    assert json.loads(
        (tmp_path / "skills" / "index.json").read_text(encoding="utf-8")
    )["skills"] == {}

    detail = admin.get("/api/admin/skills/pdf-report").json()["skill"]
    assert detail["status"] == "deleted"
    assert len(detail["versions"]) == 1


def test_bad_package_is_rejected_and_disabled_service_is_503(
    tmp_path,
) -> None:
    """含越界路径的包被拒（400）；技能服务关闭时管理接口 503。"""
    settings = _settings(tmp_path)
    _seed(settings)
    app = web_app.create_app(settings)
    admin, csrf = _client(app, "admin")

    bad = _package(extra={"../evil.md": "x"})
    assert _upload(admin, csrf, bad).status_code == 400

    disabled_settings = _settings(tmp_path, enabled=False)
    disabled_app = web_app.create_app(disabled_settings)
    disabled_admin, _ = _client(disabled_app, "admin")
    response = disabled_admin.get("/api/admin/skills")
    assert response.status_code == 503
