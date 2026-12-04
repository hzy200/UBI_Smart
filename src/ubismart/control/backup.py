"""A2 控制面数据库备份/恢复（Phase D3）。

只处理 A2 自己的业务数据库；checkpoint、工作区、API Key 不在备份范围内。
SQLite 直接复制文件；MySQL 走 mysqldump/mysql，密码通过 MYSQL_PWD 传递，
不出现在命令行。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


@dataclass(frozen=True)
class BackupResult:
    """一次备份的结果：文件路径、数据库类型（`sqlite`/`mysql`）与字节数。"""

    path: str
    kind: str
    bytes: int


def default_backup_dir() -> Path:
    """备份目录：优先 `AGENT_CONTROL_BACKUP_DIR`，否则用当前目录下 `backups/`。"""
    env = os.environ.get("AGENT_CONTROL_BACKUP_DIR", "").strip()
    return Path(env) if env else Path.cwd() / "backups"


def _stamp() -> str:
    """备份文件名用的 UTC 时间戳 `YYYYMMDD-HHMMSS`。"""
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


def _sqlite_checkpoint(source: Path) -> None:
    """对 SQLite 源库执行 WAL checkpoint，确保复制到的是完整已落盘内容。"""
    engine = create_engine(
        f"sqlite:///{source.as_posix()}", future=True
    )
    try:
        with engine.connect() as connection:
            connection.execute(text("PRAGMA wal_checkpoint(FULL)"))
    finally:
        engine.dispose()


def _mysqldump(parsed: Any, path: Path) -> None:
    """用 `mysqldump` 导出一个 MySQL 库到 `path`。

    密码经 `MYSQL_PWD` 环境变量传入，不出现在命令行/进程列表。使用
    `--single-transaction` 取得一致性快照而不锁表。失败时删除半截文件
    并抛 `RuntimeError`，避免留下不可用的备份。
    """
    exe = shutil.which("mysqldump")
    if not exe:
        raise RuntimeError(
            "未找到 mysqldump；请安装 MySQL 客户端或改用 SQLite"
        )
    database = str(parsed.database or "")
    if not database:
        raise RuntimeError("MySQL URL 缺少数据库名")
    command = [
        exe,
        "--host",
        str(parsed.host or "127.0.0.1"),
        "--port",
        str(parsed.port or 3306),
        "--single-transaction",
        "--no-tablespaces",
        "--routines",
        "--triggers",
        "--default-character-set=utf8mb4",
    ]
    if parsed.username:
        command += ["--user", str(parsed.username)]
    command.append(database)
    env = os.environ.copy()
    if parsed.password:
        env["MYSQL_PWD"] = str(parsed.password)
    with path.open("wb") as handle:
        proc = subprocess.run(
            command,
            stdout=handle,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
    if proc.returncode != 0:
        path.unlink(missing_ok=True)
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"mysqldump 失败：{detail or proc.returncode}")


def _mysql_restore(parsed: Any, source: Path) -> None:
    """用 `mysql` 客户端把 SQL 备份灌回目标库；密码同样经 `MYSQL_PWD` 传入。

    退出码非零抛 `RuntimeError`。它不负责版本对齐，调用方应在恢复后跑迁移。
    """
    exe = shutil.which("mysql")
    if not exe:
        raise RuntimeError("未找到 mysql 客户端；无法恢复 MySQL 备份")
    database = str(parsed.database or "")
    if not database:
        raise RuntimeError("MySQL URL 缺少数据库名")
    command = [
        exe,
        "--host",
        str(parsed.host or "127.0.0.1"),
        "--port",
        str(parsed.port or 3306),
    ]
    if parsed.username:
        command += ["--user", str(parsed.username)]
    command.append(database)
    env = os.environ.copy()
    if parsed.password:
        env["MYSQL_PWD"] = str(parsed.password)
    with source.open("rb") as handle:
        proc = subprocess.run(
            command,
            stdin=handle,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"mysql 恢复失败：{detail or proc.returncode}")


def _prune(directory: Path, prefix: str, keep: int) -> None:
    """按修改时间保留最新 `keep` 个备份，删除其余；`keep<=0` 时不动。"""
    if keep <= 0:
        return
    files = sorted(
        directory.glob(f"{prefix}-*"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for path in files[keep:]:
        path.unlink(missing_ok=True)


def backup(
    url: str,
    target_dir: str | Path | None = None,
    *,
    keep: int = 7,
    prefix: str = "control",
    prune: bool = False,
) -> BackupResult:
    """备份 A2 业务数据库并返回 `BackupResult`。

    `url` 是 SQLAlchemy 数据库 URL，后端按 SQLite/MySQL 分派：SQLite 先做
    WAL checkpoint 再复制文件，MySQL 走 `mysqldump`。`target_dir` 缺省用
    `default_backup_dir()`；不支持的后端抛 `RuntimeError`。

    旧备份属于持久数据：只有显式 `prune=True` 才按 `keep` 轮换删除，
    默认只新增不删除。
    """
    parsed = make_url(str(url))
    directory = Path(target_dir) if target_dir else default_backup_dir()
    directory.mkdir(parents=True, exist_ok=True)
    kind = parsed.get_backend_name()
    stamp = _stamp()
    if kind == "sqlite":
        source = Path(parsed.database or "")
        if not source.is_file():
            raise RuntimeError(f"SQLite 数据库不存在：{source}")
        path = directory / f"{prefix}-{stamp}.db"
        _sqlite_checkpoint(source)
        shutil.copy2(source, path)
    elif kind == "mysql":
        path = directory / f"{prefix}-{stamp}.sql"
        _mysqldump(parsed, path)
    else:
        raise RuntimeError(f"不支持的数据库类型：{kind}")
    # 旧备份属于持久数据：只有调用方明确传入 prune=True 才轮换删除。
    if prune:
        _prune(directory, prefix, keep)
    return BackupResult(
        path=str(path), kind=kind, bytes=path.stat().st_size
    )


def restore(
    url: str,
    source: str | Path,
    *,
    backup_current: bool = True,
    target_dir: str | Path | None = None,
) -> str:
    """从 `source` 备份文件恢复数据库，返回源文件路径。

    `backup_current=True`（默认）会在覆盖前先备份当前库，保证恢复本身可回退。
    SQLite 直接覆盖目标文件；MySQL 通过 `mysql` 客户端灌回。恢复后通常还需
    跑迁移对齐 schema 版本。失败抛 `RuntimeError`。
    """
    parsed = make_url(str(url))
    source_path = Path(source)
    if not source_path.is_file():
        raise RuntimeError(f"备份文件不存在：{source_path}")
    kind = parsed.get_backend_name()
    if backup_current:
        if kind == "sqlite":
            target = Path(parsed.database or "")
            if target.is_file():
                backup(url, target_dir)
        else:
            backup(url, target_dir)
    if kind == "sqlite":
        target = Path(parsed.database or "")
        if not str(target):
            raise RuntimeError("SQLite URL 缺少数据库路径")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, target)
    elif kind == "mysql":
        _mysql_restore(parsed, source_path)
    else:
        raise RuntimeError(f"不支持的数据库类型：{kind}")
    return str(source_path)
