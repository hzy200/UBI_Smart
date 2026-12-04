"""轻量控制检查点（L2 阶段回退）。

和 LangGraph 的恢复 checkpoint 分开：
- LangGraph checkpoint 保存完整图状态，用于崩溃/resume；
- 控制检查点只保存 contract、plan/tasks、artifact 引用、预算与早停计数，
  用于阶段门、跨阶段恢复与审计，不塞全量消息历史。

存储是 JSON 文件 + 文件锁；写入失败不阻断编排，但会记 silent failure。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ubismart.platform.filelock import FileLock
from ubismart.platform.observability import note_silent_failure

_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]+")


class ControlCheckpointStore:
    """按 thread 分目录保存轻量控制检查点的 JSON 文件存储。

    `root`/`enabled` 任一缺失都退化为 no-op：调用方无需判空即可安全调用
    `save`/`load`/`list`，关闭开关时行为与未配置一致。
    """

    def __init__(self, root: str | Path | None, *, enabled: bool = True) -> None:
        """`enabled` 与 `root` 同时为真才真正落盘，否则全部操作短路。"""
        self.root = Path(root) if root else None
        self.enabled = bool(enabled and self.root)

    def _thread_dir(self, thread_id: str) -> Path:
        """thread 的检查点目录；thread_id 过滤为安全文件名片段。"""
        assert self.root is not None
        safe = _SAFE_ID.sub("_", thread_id or "unknown")[:80]
        return self.root / safe

    def save(self, payload: Mapping[str, Any]) -> str:
        """写入一个检查点，返回其 `checkpoint_id`；禁用或失败时返回空串。

        未提供 `checkpoint_id` 时按 `stage/plan_version/时间戳` 生成；采用
        临时文件 + `replace` 的原子写，配合文件锁避免并发写撕裂。
        """
        if not self.enabled or self.root is None:
            return ""
        data = dict(payload)
        thread_id = str(data.get("thread_id", "unknown"))
        checkpoint_id = str(data.get("checkpoint_id") or "")
        if not checkpoint_id:
            checkpoint_id = (
                f"stage-{data.get('stage', 0)}-"
                f"v{data.get('plan_version', 0)}-"
                f"{int(time.time() * 1000)}"
            )
            data["checkpoint_id"] = checkpoint_id
        data.setdefault("created_at", int(time.time() * 1000))
        directory = self._thread_dir(thread_id)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"{_SAFE_ID.sub('_', checkpoint_id)}.json"
            with FileLock(target.with_suffix(".lock")):
                temp = target.with_suffix(".json.tmp")
                temp.write_text(
                    json.dumps(data, ensure_ascii=False, default=str),
                    encoding="utf-8",
                )
                temp.replace(target)
        except OSError:
            note_silent_failure("control_checkpoint_save")
            return ""
        return checkpoint_id

    def load(self, thread_id: str, checkpoint_id: str) -> dict[str, Any] | None:
        """读取单个检查点；不存在、损坏或禁用时返回 None。"""
        if not self.enabled or self.root is None:
            return None
        target = (
            self._thread_dir(thread_id)
            / f"{_SAFE_ID.sub('_', checkpoint_id)}.json"
        )
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def list(self, thread_id: str) -> list[dict[str, Any]]:
        """列出该 thread 的全部检查点，按 `created_at` 升序；损坏文件跳过。"""
        if not self.enabled or self.root is None:
            return []
        directory = self._thread_dir(thread_id)
        if not directory.exists():
            return []
        items: list[dict[str, Any]] = []
        for path in sorted(directory.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(payload, dict):
                items.append(payload)
        return sorted(
            items, key=lambda item: int(item.get("created_at", 0) or 0)
        )
