"""A2L 客户端生命周期：随客户端启停、单实例、暂停/离线。

不注册系统服务，也不做操作系统级自启；`start()` / `stop()` 由客户端
监督进程调用。单实例用 pid 锁文件实现，锁文件只防同一用户重复启动。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

STATE_STOPPED = "stopped"
STATE_RUNNING = "running"
STATE_PAUSED = "paused"
STATE_OFFLINE = "offline"


def default_lock_path() -> Path:
    """返回单实例 pid 锁文件路径；按平台放在用户可写目录。"""
    if os.name == "nt":
        base = Path(
            os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        ) / "CodingAgent"
    else:
        base = Path.home() / ".coding-agent"
    return base / "a2l.lock"


def _pid_alive(pid: int) -> bool:
    """判断 pid 对应进程是否仍在运行；用于识别遗留锁（持有者已死）。

    只做探测、不杀进程，也区分不了“同 pid 被复用”，因此仅作为锁恢复的
    best-effort 依据：误判为存活只会让本进程拒绝启动（fail closed）。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED
            if not handle:
                return False
            kernel32.CloseHandle(handle)
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class LifecycleSnapshot:
    """某一时刻的生命周期快照：状态、是否能服务、pid 与锁路径。"""

    state: str
    serving: bool
    client_id: str
    pid: int
    lock_path: str


class BrokerLifecycle:
    """A2L 生命周期状态机：`stopped → running ⇄ paused`，`running ⇄ offline`。

    状态迁移刻意收窄：`start()` 只在 `stopped` 且成功抢到锁时进入 `running`；
    `pause/resume` 只在 `running/offline` 与 `paused` 间切换；`mark_offline`
    只允许从 `running` 进入，避免“未运行却标记离线”之类的不一致状态。
    只有 `running` 才 `can_serve()`，任何非运行态都视为不可服务（fail closed）。
    """

    def __init__(
        self,
        lock_path: str | Path | None = None,
        *,
        client_id: str = "",
    ) -> None:
        """解析锁路径、记录客户端 ID 并置为 stopped。"""
        self.lock_path = Path(lock_path or default_lock_path())
        self.client_id = str(client_id or "")
        self.state = STATE_STOPPED
        self._owned = False

    def start(self) -> bool:
        """尝试进入 `running`；抢不到单实例锁或状态不对时返回 False。"""
        if self.state != STATE_STOPPED:
            return False
        if not self._acquire():
            return False
        self.state = STATE_RUNNING
        return True

    def stop(self) -> None:
        """释放单实例锁并回到 `stopped`；可重复调用。"""
        self._release()
        self.state = STATE_STOPPED

    def pause(self) -> None:
        """从运行/离线进入暂停；其它状态忽略，避免非法迁移。"""
        if self.state in {STATE_RUNNING, STATE_OFFLINE}:
            self.state = STATE_PAUSED

    def resume(self) -> None:
        """从暂停恢复为运行；非暂停态忽略。"""
        if self.state == STATE_PAUSED:
            self.state = STATE_RUNNING

    def mark_offline(self) -> None:
        """标记与 A3 断开；仅从 `running` 迁移，保留暂停语义。"""
        if self.state == STATE_RUNNING:
            self.state = STATE_OFFLINE

    def mark_online(self) -> None:
        """从离线恢复为运行；仅 `offline` 可迁移。"""
        if self.state == STATE_OFFLINE:
            self.state = STATE_RUNNING

    def can_serve(self) -> bool:
        """只有 `running` 才允许处理服务端请求（暂停/离线一律拒绝）。"""
        return self.state == STATE_RUNNING

    def snapshot(self) -> LifecycleSnapshot:
        """生成当前状态快照，供 health/doctor 展示。"""
        return LifecycleSnapshot(
            state=self.state,
            serving=self.can_serve(),
            client_id=self.client_id,
            pid=os.getpid(),
            lock_path=str(self.lock_path),
        )

    def _acquire(self) -> bool:
        """用 `O_EXCL` 创建锁文件抢占单实例；返回是否成功。

        锁文件已存在时：持有者仍存活则失败（不抢占），持有者已死则视为
        遗留锁、删除后重试一次。写入失败会清理半成品锁，避免留下坏锁。
        """
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "client_id": self.client_id,
                "started_at": datetime.now(UTC).isoformat(),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        for _ in range(2):
            try:
                fd = os.open(
                    self.lock_path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
            except FileExistsError:
                if self._owner_alive():
                    return False
                # 遗留锁：删除后重试一次。
                try:
                    self.lock_path.unlink()
                except OSError:
                    return False
                continue
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
            except OSError:
                try:
                    self.lock_path.unlink()
                except OSError:
                    pass
                return False
            self._owned = True
            return True
        return False

    def _owner_alive(self) -> bool:
        """读取锁文件里的 pid 并判断存活；解析失败一律按“已死”处理。"""
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            pid = int(data.get("pid") or 0)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return False
        return _pid_alive(pid)

    def _release(self) -> None:
        """删除自己持有的锁文件；未持有时是 no-op，删除失败也忽略。"""
        if not self._owned:
            return
        try:
            self.lock_path.unlink()
        except OSError:
            pass
        self._owned = False
