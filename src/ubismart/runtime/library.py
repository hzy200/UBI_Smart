"""`AgentRuntime` 的资料库管操（mixin）。

资料库是每用户跨工作区的：根目录不随 workspace 变化。A2 负责认证与配额
入口，A3 在这里完成解析、切块、落盘与审计，A4 的 `SandboxFs` 负责字节读写。
"""

from __future__ import annotations

from typing import Any

from ubismart.audit import AuditRecord
from ubismart.audit import models as audit_models
from ubismart.audit.logger import now_iso, truncate
from ubismart.library.embedding import make_library_embedder
from ubismart.library.models import LibraryError, LibraryNotFound
from ubismart.library.root import ensure_library_root
from ubismart.library.store import LibraryStore
from ubismart.sandbox.fs import SandboxFs


class LibraryMixin:
    """资料库方法集；只被 `AgentRuntime` 继承。"""

    def _library_store(self) -> LibraryStore:
        """按当前设置为本次调用构造 `LibraryStore`（根目录/分块/检索参数）。

        每次现建而不缓存，确保 root 与 embedder 跟随配置；资料库根在 WSL 侧。
        """
        # 资料库根是 WSL 路径。host 工作区的 runtime 会把 _sandbox 换成
        # 走 A2L 的执行代理，用它访问 WSL 目录会被宿主策略拒绝；这里改用
        # 未包装的本地沙箱（A3 本身运行在 WSL）。
        sandbox = getattr(self, "_base_sandbox", self._sandbox)
        root = ensure_library_root(
            self.settings, sandbox, self.workspace
        )
        embedder, _embedding_error = make_library_embedder(self.settings)
        return LibraryStore(
            SandboxFs(sandbox, root),
            root,
            max_items=self.settings.library_max_items,
            max_item_bytes=self.settings.library_max_item_bytes,
            max_total_bytes=self.settings.library_max_total_bytes,
            chunk_chars=self.settings.library_chunk_chars,
            chunk_overlap=self.settings.library_chunk_overlap,
            search_mode=self.settings.library_search_mode,
            embedder=embedder,
            job_stale_s=self.settings.library_job_stale_s,
            mmr_lambda=self.settings.library_mmr_lambda,
            rerank_enabled=self.settings.library_rerank_enabled,
            rerank_boost=self.settings.library_rerank_boost,
            vector_backend=self.settings.library_vector_backend,
            vector_candidates=self.settings.library_vector_candidates,
            min_score=self.settings.library_search_min_score,
            min_relative=self.settings.library_search_min_relative,
        )

    def _audit_library(
        self,
        action: str,
        item_id: str,
        *,
        ok: bool,
        detail: str = "",
        added: int = 0,
    ) -> None:
        """写一条资料库审计记录（动作、条目、结果、详情与新增字节数）。"""
        self._audit(
            AuditRecord(
                ts=now_iso(),
                kind=audit_models.LIBRARY,
                workspace=self.workspace,
                path=item_id,
                action=action,
                ok=ok,
                added=added,
                detail=truncate(detail),
            )
        )

    def _audit_library_job(self, job: dict[str, Any]) -> None:
        """把异步资料任务的状态落成审计；仅 `status == ready` 视为成功。"""
        action = str(job.get("action", "reindex"))
        item_id = str(job.get("item_id") or job.get("job_id") or "")
        status = str(job.get("status", ""))
        detail = (
            f"job={job.get('job_id', '')} status={status}"
            f" stage={job.get('stage', '')}"
        )
        error = str(job.get("error", ""))
        if error:
            detail += f" error={error}"
        self._audit_library(
            action,
            item_id,
            ok=status == "ready",
            detail=detail,
        )

    def library_start_ingest(
        self,
        name: str,
        data: bytes,
        *,
        content_type: str = "",
    ) -> dict[str, Any]:
        """把一份资料写入收件箱并排入解析/索引任务。

        参数：`name` 原始文件名，`data` 内容字节，`content_type` MIME 类型。
        返回 `{"item": ..., "job": ...}`；`duplicate` 表示内容已存在。
        `LibraryError` 先记失败审计再原样抛出。
        """
        try:
            started = self._library_store().start_ingest(
                name, data, content_type=content_type
            )
        except LibraryError as exc:
            self._audit_library("ingest", "", ok=False, detail=str(exc))
            raise
        item = started.get("item") or {}
        job = started.get("job")
        self._audit_library(
            "ingest",
            str(item.get("item_id", "")),
            ok=bool(started.get("duplicate")) or isinstance(job, dict),
            detail=(
                "duplicate"
                if started.get("duplicate")
                else f"queued job={job.get('job_id', '')}"
                if isinstance(job, dict)
                else "queued"
            ),
            added=int(item.get("size", 0) or 0),
        )
        return started

    def library_process_job(self, job_id: str) -> dict[str, Any]:
        """处理指定资料任务，回写其结果与审计。"""
        job = self._library_store().process_job(job_id)
        self._audit_library_job(job)
        return job

    def library_fail_job(self, job_id: str, error: str) -> dict[str, Any]:
        """把指定资料任务标记为失败，并记录错误原因与审计。"""
        job = self._library_store().fail_job(job_id, error)
        self._audit_library_job(job)
        return job

    def library_get_job(self, job_id: str) -> dict[str, Any]:
        """读取资料任务；不存在时抛 `LibraryNotFound`。"""
        job = self._library_store().get_job(job_id)
        if job is None:
            raise LibraryNotFound("资料任务不存在")
        return job

    def library_list_jobs(self, *, limit: int = 50) -> dict[str, Any]:
        """列出资料任务（按 `limit` 截断），返回 `{"jobs": [...]}`。"""
        return {"jobs": self._library_store().list_jobs(limit=limit)}

    def library_cancel_job(self, job_id: str) -> dict[str, Any]:
        """取消指定资料任务并写审计。"""
        job = self._library_store().cancel_job(job_id)
        self._audit_library(
            "cancel",
            str(job.get("item_id") or job_id),
            ok=True,
            detail=f"job={job_id}",
        )
        return job

    def library_start_reindex(self, item_id: str) -> dict[str, Any]:
        """为单条资料排入重建索引任务并写审计。"""
        started = self._library_store().start_reindex(item_id)
        job = started.get("job") or {}
        self._audit_library(
            "reindex",
            item_id,
            ok=True,
            detail=f"queued job={job.get('job_id', '')}",
        )
        return started

    def library_start_reindex_all(self) -> dict[str, Any]:
        """为全部资料排入重建索引任务并写审计。"""
        started = self._library_store().start_reindex_all()
        job = started.get("job") or {}
        self._audit_library(
            "reindex_all",
            str(job.get("job_id", "")),
            ok=True,
            detail=f"queued {job.get('total', 0)} items",
        )
        return started

    def library_reindex_all(self) -> dict[str, Any]:
        """同步重建全部资料索引并记录任务审计。"""
        job = self._library_store().reindex_all()
        self._audit_library_job(job)
        return job

    def library_ingest(
        self,
        name: str,
        data: bytes,
        *,
        content_type: str = "",
    ) -> dict[str, Any]:
        """同步摄取一份资料并返回条目；失败先记审计再原样抛出。"""
        try:
            item = self._library_store().ingest(
                name, data, content_type=content_type
            )
        except LibraryError as exc:
            self._audit_library(
                "ingest", "", ok=False, detail=str(exc)
            )
            raise
        self._audit_library(
            "ingest",
            str(item.get("item_id", "")),
            ok=str(item.get("status", "")) == "ready",
            detail=str(item.get("error", ""))
            or str(item.get("status", "")),
            added=int(item.get("size", 0) or 0),
        )
        return item

    def library_list(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str = "",
        tag: str = "",
        q: str = "",
    ) -> dict[str, Any]:
        """分页列出资料条目，并附带存储用量统计。"""
        store = self._library_store()
        page = store.list_page(
            limit=limit,
            offset=offset,
            status=status,
            tag=tag,
            query=q,
        )
        return {**page, "usage": store.stats()}

    def library_get(self, item_id: str) -> dict[str, Any]:
        """读取单条资料元数据；不存在时抛 `LibraryNotFound`。"""
        item = self._library_store().get(item_id)
        if item is None:
            raise LibraryNotFound("资料条目不存在")
        return item

    def library_detail(
        self, item_id: str, *, chunk_limit: int = 20
    ) -> dict[str, Any]:
        """读取单条资料详情（含前 `chunk_limit` 个分块）。"""
        detail = self._library_store().get_detail(
            item_id, chunk_limit=chunk_limit
        )
        if detail is None:
            raise LibraryNotFound("资料条目不存在")
        return detail

    def library_set_tags(
        self, item_id: str, tags: list[str]
    ) -> dict[str, Any]:
        """覆盖设置条目标签并写审计。"""
        item = self._library_store().set_tags(item_id, tags)
        self._audit_library(
            "tags",
            item_id,
            ok=True,
            detail=",".join(str(tag) for tag in item.get("tags") or []),
        )
        return item

    def library_delete(
        self, item_id: str, *, purge: bool = False
    ) -> dict[str, Any]:
        """删除条目；`purge=True` 为物理清除，否则只做软删。"""
        item = self._library_store().delete(item_id, purge=purge)
        self._audit_library(
            "delete",
            item_id,
            ok=True,
            detail="purge" if purge else "soft",
        )
        return item

    def library_reindex(self, item_id: str) -> dict[str, Any]:
        """同步重建单条资料索引并写审计。"""
        item = self._library_store().reindex(item_id)
        self._audit_library(
            "reindex",
            item_id,
            ok=str(item.get("status", "")) == "ready",
            detail=str(item.get("error", ""))
            or str(item.get("status", "")),
        )
        return item

    def library_search(
        self,
        query: str,
        *,
        top_k: int = 8,
        mode: str = "",
        tags: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按 `query` 检索资料库，返回前 `top_k` 条命中。

        `mode` 为空时用配置默认检索方式；`tags` 用于按标签过滤。
        """
        return self._library_store().search(
            query, top_k=top_k, mode=mode, tags=tags
        )
