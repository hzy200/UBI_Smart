"""请求体上限：工作区上传走单独上限，其余端点保持原限制。"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ubismart.web.middleware import BodySizeLimitMiddleware
from ubismart.web.routes.library import LIBRARY_UPLOAD_PATHS


def _client() -> TestClient:
    """搭一个挂了三档请求体上限的应用，暴露几条不同路径用于比对限值。"""
    app = FastAPI()

    @app.post("/api/workspaces/x/uploads")
    async def workspace_upload() -> dict:
        """工作区上传路由的测试端点。"""
        return {"ok": True}

    @app.post("/api/other/uploads")
    async def other_upload() -> dict:
        """其他上传路径的测试端点。"""
        return {"ok": True}

    @app.post("/api/normal")
    async def normal() -> dict:
        """普通请求路径的测试端点。"""
        return {"ok": True}

    @app.post("/api/library/items")
    async def library_upload() -> dict:
        """知识库上传路径的测试端点。"""
        return {"ok": True}

    @app.post("/api/v1/library/items")
    async def library_v1_upload() -> dict:
        """v1 知识库上传路径的测试端点。"""
        return {"ok": True}

    app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=10,
        upload_max_bytes=20,
        upload_paths=LIBRARY_UPLOAD_PATHS,
        workspace_upload_max_bytes=100,
    )
    return TestClient(app)


def test_workspace_upload_uses_large_limit() -> None:
    """工作区上传走单独的大上限（100），50 字节应放行（200）。"""
    response = _client().post(
        "/api/workspaces/x/uploads", content=b"x" * 50
    )
    assert response.status_code == 200


def test_other_upload_uses_attachment_limit() -> None:
    """非工作区上传只拿附件上限（20），50 字节应被 413 拒绝。"""
    response = _client().post("/api/other/uploads", content=b"x" * 50)
    assert response.status_code == 413


def test_normal_endpoint_uses_base_limit() -> None:
    """普通端点使用基础上限（10），50 字节应被 413 拒绝。"""
    response = _client().post("/api/normal", content=b"x" * 50)
    assert response.status_code == 413


def test_library_upload_uses_explicit_path_limit() -> None:
    """资料库显式路径（含尾部斜杠与 v1 前缀）使用上传上限，15 字节放行。"""
    client = _client()
    for path in ("/api/library/items", "/api/library/items/"):
        response = client.post(path, content=b"x" * 15)
        assert response.status_code == 200
    response = client.post("/api/v1/library/items", content=b"x" * 15)
    assert response.status_code == 200


def test_library_upload_still_rejects_over_the_limit() -> None:
    """资料库上传虽放宽到 20，但超过时仍应返回 413。"""
    response = _client().post("/api/library/items", content=b"x" * 50)
    assert response.status_code == 413
