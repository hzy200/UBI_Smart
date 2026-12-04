"""Phase D3：SQLite 控制面备份/恢复。"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ubismart.control import backup as backup_module
from ubismart.control.backup import (
    _mysql_restore,
    _mysqldump,
    _prune,
    backup,
    default_backup_dir,
    restore,
)
from ubismart.control.store import ControlStore

pytestmark = pytest.mark.regression


def _url(tmp_path: Path) -> str:
    """返回指向临时目录控制库的 SQLite URL。"""
    return f"sqlite:///{tmp_path / 'control.db'}"


def test_sqlite_backup_and_restore(tmp_path) -> None:
    """SQLite 备份产出文件；改动数据库后恢复能还原到备份时的会话内容。"""
    url = _url(tmp_path)
    store = ControlStore(url)
    store.save_sessions(
        "local", [{"thread_id": "t1", "title": "before"}], set()
    )
    store.close()

    result = backup(url, tmp_path / "backups", keep=7)
    path = Path(result.path)
    assert path.is_file()
    assert result.kind == "sqlite"
    assert result.bytes > 0

    store = ControlStore(url, auto_create=False)
    store.save_sessions(
        "local", [{"thread_id": "t1", "title": "after"}], set()
    )
    store.close()

    restore(url, path, backup_current=False)
    store = ControlStore(url, auto_create=False)
    rows, deleted = store.load_sessions("local")
    assert rows[0]["title"] == "before"
    assert deleted == set()
    store.close()


def test_restore_missing_backup_fails(tmp_path) -> None:
    """备份文件不存在时恢复抛 RuntimeError，提示信息含「不存在」。"""
    url = _url(tmp_path)
    ControlStore(url).close()
    try:
        restore(url, tmp_path / "missing.db", backup_current=False)
    except RuntimeError as exc:
        assert "不存在" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("缺失备份应该报错")


def test_default_backup_dir_prefers_env(tmp_path, monkeypatch) -> None:
    """默认备份目录优先读环境变量；未设时回落到 cwd/backups。"""
    monkeypatch.setenv("AGENT_CONTROL_BACKUP_DIR", str(tmp_path / "bk"))
    assert default_backup_dir() == tmp_path / "bk"

    monkeypatch.delenv("AGENT_CONTROL_BACKUP_DIR")
    monkeypatch.chdir(tmp_path)
    assert default_backup_dir() == tmp_path / "backups"


def test_prune_keeps_newest_and_ignores_nonpositive_keep(tmp_path) -> None:
    """只保留最新 keep 份（按 mtime）；keep<=0 时不删除任何文件。"""
    for index in range(3):
        path = tmp_path / f"control-{index}.db"
        path.write_text(str(index), encoding="utf-8")
        os.utime(path, (index, index))

    _prune(tmp_path, "control", 2)
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "control-1.db",
        "control-2.db",
    ]

    _prune(tmp_path, "control", 0)
    assert len(list(tmp_path.iterdir())) == 2


def test_sqlite_backup_missing_source_fails(tmp_path) -> None:
    """源数据库文件缺失时备份报「不存在」，不产出空备份。"""
    with pytest.raises(RuntimeError, match="不存在"):
        backup(f"sqlite:///{tmp_path / 'missing.db'}", tmp_path)


def test_unsupported_backend_fails(tmp_path) -> None:
    """非 sqlite/mysql 的后端在备份与恢复两侧都明确报「不支持」。"""
    with pytest.raises(RuntimeError, match="不支持"):
        backup("postgresql://u@h/db", tmp_path)

    source = tmp_path / "dump.sql"
    source.write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError, match="不支持"):
        restore(
            "postgresql://u@h/db",
            source,
            backup_current=False,
            target_dir=tmp_path,
        )


def test_mysql_dump_passes_password_via_env(tmp_path, monkeypatch) -> None:
    """MySQL 导出把密码经 MYSQL_PWD 环境变量传入，不出现在命令行参数里。"""
    calls: dict[str, object] = {}

    def fake_run(command, **kwargs):
        """捕获命令与环境变量，模拟导出成功。"""
        calls["command"] = command
        calls["env"] = kwargs["env"]
        kwargs["stdout"].write(b"SQL")
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(
        backup_module.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(backup_module.subprocess, "run", fake_run)

    result = backup(
        "mysql+pymysql://user:secret@db.local:3307/app",
        tmp_path,
        prefix="control",
    )

    assert result.kind == "mysql"
    assert result.path.endswith(".sql")
    assert Path(result.path).read_bytes() == b"SQL"
    command = calls["command"]
    assert "--user" in command and "user" in command
    assert all("secret" not in str(part) for part in command)
    assert calls["env"]["MYSQL_PWD"] == "secret"
    assert command[-1] == "app"


def test_mysql_dump_failure_removes_partial_file(
    tmp_path, monkeypatch
) -> None:
    """导出失败时报错并删除写了一半的文件，避免留下损坏的备份。"""
    seen: list[Path] = []

    def fake_run(command, **kwargs):
        """模拟导出失败并记录半成品文件路径。"""
        seen.append(Path(kwargs["stdout"].name))
        return SimpleNamespace(returncode=2, stderr=b"denied")

    monkeypatch.setattr(
        backup_module.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(backup_module.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="denied"):
        backup("mysql+pymysql://u:p@h/app", tmp_path)
    assert seen and not seen[0].exists()


def test_mysql_requires_client_and_database(tmp_path, monkeypatch) -> None:
    """缺 mysqldump 客户端或缺数据库名时直接报错，不生硬拼命令。"""
    monkeypatch.setattr(backup_module.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="mysqldump"):
        backup("mysql+pymysql://u:p@h/app", tmp_path)

    monkeypatch.setattr(
        backup_module.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    with pytest.raises(RuntimeError, match="数据库名"):
        backup("mysql+pymysql://u:p@h/", tmp_path)


def test_mysql_restore_success_and_missing_client(
    tmp_path, monkeypatch
) -> None:
    """恢复把 dump 内容经 stdin 灌入；缺 mysql 客户端时报错。"""
    source = tmp_path / "dump.sql"
    source.write_text("SQL", encoding="utf-8")
    calls: dict[str, object] = {}

    def fake_run(command, **kwargs):
        """捕获恢复命令、输入数据与环境变量。"""
        calls["command"] = command
        calls["data"] = kwargs["stdin"].read()
        calls["env"] = kwargs["env"]
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(
        backup_module.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(backup_module.subprocess, "run", fake_run)
    _mysql_restore(
        backup_module.make_url("mysql+pymysql://u:p@h/app"), source
    )
    assert calls["data"] == b"SQL"

    monkeypatch.setattr(backup_module.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="mysql 客户端"):
        _mysql_restore(
            backup_module.make_url("mysql+pymysql://u:p@h/app"), source
        )


def test_mysql_restore_requires_database(tmp_path, monkeypatch) -> None:
    """恢复目标 URL 缺数据库名时报「数据库名」错误。"""
    source = tmp_path / "dump.sql"
    source.write_text("SQL", encoding="utf-8")
    monkeypatch.setattr(
        backup_module.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    with pytest.raises(RuntimeError, match="数据库名"):
        _mysql_restore(backup_module.make_url("mysql+pymysql://u:p@h/"), source)


def test_mysqldump_requires_database(monkeypatch, tmp_path) -> None:
    """导出目标 URL 缺数据库名时同样拒绝执行。"""
    monkeypatch.setattr(
        backup_module.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    with pytest.raises(RuntimeError, match="数据库名"):
        _mysqldump(
            backup_module.make_url("mysql+pymysql://u:p@h/"),
            tmp_path / "x.sql",
        )


def test_mysql_restore_failure_raises(tmp_path, monkeypatch) -> None:
    """mysql 客户端返回非 0 时抛「mysql 恢复失败」并带上 stderr。"""
    source = tmp_path / "dump.sql"
    source.write_text("SQL", encoding="utf-8")
    monkeypatch.setattr(
        backup_module.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(
        backup_module.subprocess,
        "run",
        lambda command, **kwargs: SimpleNamespace(
            returncode=3, stderr=b"denied"
        ),
    )
    with pytest.raises(RuntimeError, match="mysql 恢复失败"):
        _mysql_restore(
            backup_module.make_url("mysql+pymysql://u:p@h/app"), source
        )


def test_restore_mysql_flow_with_current_backup(
    tmp_path, monkeypatch
) -> None:
    """backup_current=True 时先备份当前库再恢复；两次恢复都消费同一 dump。"""
    source = tmp_path / "dump.sql"
    source.write_text("SQL", encoding="utf-8")
    restored: list[bytes] = []

    def fake_run(command, **kwargs):
        """按 stdout/stdin 模拟导出或恢复并记录恢复数据。"""
        if kwargs.get("stdout") is not None:
            kwargs["stdout"].write(b"current")
        if kwargs.get("stdin") is not None:
            restored.append(kwargs["stdin"].read())
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(
        backup_module.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(backup_module.subprocess, "run", fake_run)

    target_dir = tmp_path / "bk"
    restore(
        "mysql+pymysql://u:p@h/app",
        source,
        backup_current=True,
        target_dir=target_dir,
    )
    restore(
        "mysql+pymysql://u:p@h/app",
        source,
        backup_current=False,
        target_dir=target_dir,
    )

    assert list(target_dir.glob("control-*.sql"))
    assert restored == [b"SQL", b"SQL"]


def test_restore_backs_up_current_database(tmp_path) -> None:
    """SQLite 恢复在覆盖前会先给当前库生成一份 control-*.db 备份。"""
    url = _url(tmp_path)
    ControlStore(url).close()
    source = backup(url, tmp_path / "backups")

    target_dir = tmp_path / "auto"
    restore(
        url,
        source.path,
        backup_current=True,
        target_dir=target_dir,
    )
    assert list(target_dir.glob("control-*.db"))
