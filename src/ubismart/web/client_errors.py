"""前端错误摘要的落盘。

只追加 JSONL，超过上限时滚动截断，避免被异常页面刷爆磁盘。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
MAX_BYTES = 1_000_000


def append_client_error(path: Path, record: dict[str, Any]) -> None:
    """把一条前端错误摘要以 JSONL 追加到 `path`。

    前端可匿名上报，属于不可信输入：只追加、不执行内容。为避免被异常
    页面刷爆磁盘，写入前按 `MAX_BYTES` 检查，超限则清空后重写。加锁保证
    同进程内多线程写入不会交错。

    参数:
        path: 目标 JSONL 文件（父目录会自动创建）。
        record: 已由路由层裁剪/脱敏的摘要字典。
    副作用:
        写盘；跨线程串行化。
    """
    line = json.dumps(record, ensure_ascii=False) + "\n"
    encoded = line.encode("utf-8")
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        if size + len(encoded) > MAX_BYTES:
            path.write_text("", encoding="utf-8")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
