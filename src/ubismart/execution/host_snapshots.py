"""把 A2L 快照 op 适配成 SnapshotStore 的工具层接口。

工具层（`tools/files.py`）只依赖 save/write_with_snapshot/... 这些方法名；
真正的快照内容与校验清单都在 A2L 工作区外。
"""

from __future__ import annotations

import base64
from typing import Any

from ubismart.execution.host_file_access import (
    CHUNK_BYTES,
    HostCallerProtocol,
    _relative,
)
from ubismart.sandbox.snapshots import RestoreResult, SnapshotEntry


class HostSnapshotStore:
    """`SnapshotStore` 的 host 实现：快照字节与校验清单都在 A2L 工作区外。

    工具层只依赖方法名，不感知快照实际落在 `/mnt` 还是 NTFS 上；所有
    读写都经 typed op，`_absent` 缓存用于区分"写前不存在"与"内容为空"。
    """

    root = ""

    def __init__(
        self,
        caller: HostCallerProtocol,
        *,
        workspace_id: str,
        root_handle: str,
        grant_id: str = "",
    ) -> None:
        """绑定工作区引用；不持有快照绝对路径。"""
        self.caller = caller
        self.workspace = {
            "workspace_id": str(workspace_id),
            "kind": "host",
            "root_handle": str(root_handle),
        }
        self.grant_id = str(grant_id)
        self._absent: dict[str, bool] = {}

    def _call(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """统一 typed op 调用，返回防御性拷贝的响应字典。"""
        return dict(
            self.caller.call(
                kind,
                workspace=self.workspace,
                payload=payload,
                grant_id=self.grant_id,
            )
            or {}
        )

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def _write(self, path: str, content: str) -> dict[str, Any]:
        """用 begin/chunk/commit 协议写一份文件；失败时 abort 已开的 upload。"""
        relative = _relative(path)
        data = content.encode("utf-8")
        upload = self._call("host.write_begin", {"path": relative})
        upload_id = str(upload.get("upload_id") or "")
        if not upload_id:
            raise RuntimeError("write_begin 未返回 upload_id")
        try:
            for offset in range(0, len(data), CHUNK_BYTES):
                self._call(
                    "host.write_chunk",
                    {
                        "upload_id": upload_id,
                        "offset": offset,
                        "data_b64": base64.b64encode(
                            data[offset : offset + CHUNK_BYTES]
                        ).decode("ascii"),
                    },
                )
            return self._call(
                "host.write_commit", {"upload_id": upload_id}
            )
        except Exception:
            try:
                self._call(
                    "host.write_abort", {"upload_id": upload_id}
                )
            except Exception:  # noqa: BLE001
                pass
            raise

    def save(self, path: str, original: str, *, existed: bool = True) -> str:
        """对目标留快照并返回快照 id；`original` 不入参，由 A2L 读取磁盘内容。"""
        data = self._call(
            "host.snapshot_save", {"path": _relative(path)}
        )
        return str(data.get("snapshot_id") or "")

    def write_with_snapshot(
        self,
        path: str,
        content: str,
        original: str,
        *,
        existed: bool,
    ) -> str:
        """写前留底并写入新内容，返回本次写入对应的快照 id。"""
        result = self._write(path, content)
        return str(result.get("snapshot_id") or "")

    def move_with_snapshot(
        self,
        source: str,
        destination: str,
        content: str,
        dest_original: str,
        *,
        dest_existed: bool,
    ) -> tuple[str, str]:
        """移动文件：源与目标各自留底，返回 `(源快照id, 目标快照id)`。"""
        source_id = self.save(source, content, existed=True)
        dest_id = self.write_with_snapshot(
            destination,
            content,
            dest_original,
            existed=dest_existed,
        )
        return source_id, dest_id

    def write_many_with_snapshots(
        self,
        entries: list[tuple[str, str, str, bool]],
    ) -> dict[str, str]:
        """批量写：先全部 begin/chunk，再用一次 commit 落盘。

        任一环节失败会 abort 所有已开的 upload，保证不会留下半批改动；
        返回 `{相对路径: 快照id}` 映射。
        """
        if not entries:
            return {}
        uploads: list[str] = []
        paths: list[str] = []
        try:
            for path, content, _original, _existed in entries:
                relative = _relative(path)
                data = content.encode("utf-8")
                upload = self._call(
                    "host.write_begin", {"path": relative}
                )
                upload_id = str(upload.get("upload_id") or "")
                if not upload_id:
                    raise RuntimeError("write_begin 未返回 upload_id")
                uploads.append(upload_id)
                paths.append(relative)
                for offset in range(0, len(data), CHUNK_BYTES):
                    self._call(
                        "host.write_chunk",
                        {
                            "upload_id": upload_id,
                            "offset": offset,
                            "data_b64": base64.b64encode(
                                data[offset : offset + CHUNK_BYTES]
                            ).decode("ascii"),
                        },
                    )
            result = self._call(
                "host.write_many_commit", {"uploads": uploads}
            )
        except Exception:
            for upload_id in uploads:
                try:
                    self._call(
                        "host.write_abort", {"upload_id": upload_id}
                    )
                except Exception:  # noqa: BLE001
                    pass
            raise
        written = result.get("written")
        if not isinstance(written, list):
            raise RuntimeError("write_many_commit 返回格式错误")
        mapping: dict[str, str] = {}
        for index, item in enumerate(written):
            if index < len(paths):
                mapping[paths[index]] = str(
                    item.get("snapshot_id") or ""
                )
        return mapping

    def save_many(
        self, items: list[tuple[str, str, bool]]
    ) -> list[str]:
        """逐项留快照，返回与输入同序的快照 id 列表。"""
        return [
            self.save(path, original, existed=existed)
            for path, original, existed in items
        ]

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def _entries(self, *, path: str | None = None) -> list[SnapshotEntry]:
        """拉取快照清单并顺带刷新 `_absent` 标记；坏条目直接跳过。"""
        payload: dict[str, Any] = {"limit": 1000}
        if path is not None:
            payload["path"] = _relative(path)
        data = self._call("host.snapshot_list", payload)
        raw = data.get("entries")
        entries: list[SnapshotEntry] = []
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                snapshot_id = str(item.get("snapshot_id") or "")
                relpath = str(item.get("path") or "")
                if not snapshot_id or not relpath:
                    continue
                self._absent[snapshot_id] = bool(item.get("absent"))
                entries.append(
                    SnapshotEntry(snapshot_id=snapshot_id, path=relpath)
                )
        return entries

    def list(self, *, limit: int = 0) -> list[SnapshotEntry]:
        """列出快照条目；`limit<=0` 表示不额外截断。"""
        entries = self._entries()
        return entries[:limit] if limit and limit > 0 else entries

    def latest_for(self, path: str) -> SnapshotEntry | None:
        """返回某路径最新一条快照；无记录时返回 None。"""
        entries = self._entries(path=path)
        return entries[0] if entries else None

    def find(
        self, snapshot_id: str, path: str | None = None
    ) -> SnapshotEntry | None:
        """按 id（可加路径过滤）查找快照条目；未命中返回 None。"""
        wanted = _relative(path) if path else None
        for entry in self._entries(path=wanted):
            if entry.snapshot_id != snapshot_id:
                continue
            if wanted is not None and entry.path != wanted:
                continue
            return entry
        return None

    def was_absent(self, entry: SnapshotEntry) -> bool:
        """判断留底时文件是否原本不存在；用于恢复时决定删除还是写回。"""
        return bool(self._absent.get(entry.snapshot_id, False))

    # ------------------------------------------------------------------
    # 恢复
    # ------------------------------------------------------------------
    def restore(
        self, entry: SnapshotEntry, path: str | None = None
    ) -> RestoreResult:
        """按快照恢复；A2L 会在恢复前再留一份 undo 快照并返回其 id。"""
        data = self._call(
            "host.restore",
            {
                "snapshot_id": entry.snapshot_id,
                "path": path or entry.path,
            },
        )
        return RestoreResult(
            ok=True,
            path=str(data.get("path") or entry.path),
            snapshot_id=str(
                data.get("snapshot_id") or entry.snapshot_id
            ),
            undo_snapshot_id=(
                str(data["undo_snapshot_id"])
                if data.get("undo_snapshot_id")
                else None
            ),
            added=int(data.get("added") or 0),
            removed=int(data.get("removed") or 0),
            diff=str(data.get("diff") or ""),
            message=str(data.get("message") or ""),
        )
