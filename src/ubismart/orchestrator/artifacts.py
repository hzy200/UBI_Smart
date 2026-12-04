"""fan-in artifact store。

`worker_context` 是给模型看的压缩文本；完整结果落盘，供主 agent 或用户
按需追溯。路径固定在 `.agent/artifacts/<run>/<task>/attempt-N/result.json`，
不会随会话/重试互相覆盖。

落盘失败**不能拖垮运行**：artifact 是诊断能力，不是正确性前提。
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from typing import Any

from ubismart.sandbox.fs import SandboxFs, SandboxFsError
from ubismart.sandbox.pathguard import SandboxPathError
from ubismart.sandbox.wsl_exec import WslSandbox

ARTIFACT_DIRNAME = ".agent/artifacts"
MAX_ARTIFACT_CHARS = 200_000


def _safe_name(value: str) -> str:
    """把任意 id 变成可安全落盘的文件名片段。

    保留字母/数字/`_.-`，其余替换为 `_` 并截断到 40 字符；再拼一段 sha1
    前缀，避免不同原文截断/替换后撞名，导致 artifact 互相覆盖。
    """
    text = re.sub(r"[^A-Za-z0-9_.-]", "_", value)[:40]
    digest = hashlib.sha1(value.encode("utf-8")).hexdigest()[:8]
    return f"{text}-{digest}" if text else digest


def make_run_id(thread_id: str, started_at: str) -> str:
    """生成一次运行的 artifact 目录名。

    `started_at` 通常取 `%Y%m%dT%H%M%S` 墙钟；与 thread 一并哈希，保证
    同一会话多次运行落到不同 run 目录，不会互相覆盖。
    """
    return _safe_name(f"{thread_id or 'run'}-{started_at}")


def _compact(value: Any, *, text_limit: int, list_limit: int) -> Any:
    """按字段截断，保证截断后的 artifact 仍是合法 JSON。

    直接切 JSON 字符串会在任意位置断开引号/括号，artifact 反而不可读。
    """
    if isinstance(value, str):
        if len(value) <= text_limit:
            return value
        return value[:text_limit] + f"…（已截断，原长 {len(value)}）"
    if isinstance(value, list):
        items = [
            _compact(item, text_limit=text_limit, list_limit=list_limit)
            for item in value[:list_limit]
        ]
        if len(value) > list_limit:
            items.append(f"…（其余 {len(value) - list_limit} 项已省略）")
        return items
    if isinstance(value, dict):
        return {
            str(key): _compact(
                item, text_limit=text_limit, list_limit=list_limit
            )
            for key, item in value.items()
        }
    return value


class ArtifactStore:
    """把 fan-in 的完整 worker 结果落到工作区 `.agent/artifacts/`。

    所有写入都经 `SandboxFs`（A4 执行面），路径相对 `root` 固定，因此
    沙箱侧与宿主侧看到的都是工作区内的同一份 artifact；读写失败只降级
    为“无 artifact”，由调用方按可追溯性缺失处理。
    """

    def __init__(self, sandbox: WslSandbox, root: str, run_id: str) -> None:
        """绑定沙箱、工作区根与 run id；构造过程本身不落盘、不 IO。"""
        self._fs = SandboxFs(sandbox, root)
        self._root = root
        self._run = _safe_name(run_id)

    def _build(
        self, result: dict[str, Any]
    ) -> tuple[str, str, str]:
        """返回 `(相对路径, payload, 绝对路径)`；不落盘。"""
        task = _safe_name(str(result.get("task_id", "task")))
        attempt = max(1, int(result.get("attempt", 1) or 1))
        rel = posixpath.join(
            ARTIFACT_DIRNAME,
            self._run,
            task,
            f"attempt-{attempt}",
            "result.json",
        )
        payload = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        if len(payload) > MAX_ARTIFACT_CHARS:
            compacted = _compact(
                result, text_limit=4_000, list_limit=40
            )
            payload = json.dumps(
                {
                    "truncated": True,
                    "note": f"artifact 超过 {MAX_ARTIFACT_CHARS} 字符，已按字段截断",
                    "result": compacted,
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        if len(payload) > MAX_ARTIFACT_CHARS:
            compacted = _compact(result, text_limit=800, list_limit=10)
            payload = json.dumps(
                {
                    "truncated": True,
                    "note": "artifact 超限，已再次压缩字段",
                    "result": compacted,
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        return rel, payload, posixpath.join(self._root, rel)

    def save_result(self, result: dict[str, Any]) -> str:
        """写一条 WorkerResult；返回相对工作区根的 artifact 路径。"""
        rel, payload, full_path = self._build(result)
        try:
            self._fs.write_text(full_path, payload)
        except (SandboxFsError, SandboxPathError):
            return ""
        return rel

    def save_many(self, results: list[dict[str, Any]]) -> list[str]:
        """一次沙箱往返写多条结果；返回与输入对齐的路径列表。

        失败时整批返回空串：artifact 是诊断能力，不能拖垮运行；批量写
        的“全量校验后一次落盘”也保证不会留下半批文件。
        """
        if not results:
            return []
        built = [self._build(result) for result in results]
        files = {
            full_path: payload for _rel, payload, full_path in built
        }
        if not files:
            return ["" for _ in built]
        try:
            self._fs.write_many(files)
        except (SandboxFsError, SandboxPathError):
            return ["" for _ in built]
        return [rel for rel, _payload, _full in built]
