"""Phase 3D：实时用户干预的指令队列。

`AgentRuntime.steer()` 把用户命令放进这里；图节点在**边界**消费。
队列按 thread 隔离。配置了 `directory` 时，未消费指令与 pause 标记会
落盘到宿主 `.agent/steering/`，因此进程重启后仍能通过 `resume` 恢复。

为什么不是 LangGraph state：
- 命令是**外部输入**，不属于模型可写的状态；
- worker 需要非破坏性地轮询 cancel（`cancel_requested`），而 state 更新与图
  执行是串行的，做不到运行中读取；
- pause 恢复时节点会从头重跑，队列必须能跨这次重跑保留/回填。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from ubismart.platform.filelock import FileLock, NullLock

# resume 不走队列：它必须把挂起的图唤醒（Command(resume=...)），
# 放进队列只会在恢复之后才被消费，语义不对。
STEERING_ACTIONS = frozenset(
    {"pause", "cancel", "add", "replan", "abort", "rollback", "patch"}
)

# patch 只能改契约字段；不能用它直接改任务图或审批状态。
PATCH_FIELDS = frozenset({"goal", "constraints", "known", "unknown"})

# /add 只允许只读角色。写任务需要明确的 write_scope，自由文本无法安全推断，
# 而且并发写还受 scope 不重叠约束（见 orchestrator/graph.py）。
ADD_ROLES = frozenset({"explore", "test", "review"})


@dataclass(frozen=True, slots=True)
class SteeringCommand:
    """一条用户干预指令。"""

    action: str
    text: str = ""
    role: str = "explore"
    source: str = "user"
    ts: str = ""
    # 所属 run。空串表示旧格式/未绑定，下一轮 begin_run 会按陈旧指令清掉。
    run_id: str = ""
    # 结构化扩展（当前 patch 使用）；保持可选，旧队列文件仍可加载。
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """校验动作合法性与 add/rollback 的角色与参数约束。"""
        if self.action not in STEERING_ACTIONS:
            raise ValueError(f"不支持的 steering 动作：{self.action}")
        if self.action == "add" and self.role not in ADD_ROLES:
            raise ValueError(f"/add 只支持只读角色：{sorted(ADD_ROLES)}")
        if self.action == "rollback":
            try:
                steps = int(self.text)
            except (TypeError, ValueError) as exc:
                raise ValueError("rollback 的 text 必须是正整数步数") from exc
            if steps < 1:
                raise ValueError("rollback 的步数必须 >= 1")
        if self.action == "patch":
            try:
                patch = json.loads(self.text or "{}")
            except ValueError as exc:
                raise ValueError("patch 的 text 必须是 JSON 对象") from exc
            if not isinstance(patch, dict):
                raise ValueError("patch 的 text 必须是 JSON 对象")
            unknown = set(patch) - PATCH_FIELDS
            if unknown:
                raise ValueError(
                    f"patch 不支持字段：{sorted(unknown)}；"
                    f"只允许 {sorted(PATCH_FIELDS)}"
                )
            if not self.payload:
                object.__setattr__(self, "payload", dict(patch))


class SteeringController:
    """按 thread_id 存放待消费指令与暂停标记。

    `directory=None` 时保持纯内存行为（单测/嵌入式调用）；
    传入目录后每次变更都会原子落盘，构造时按需懒加载。
    """

    def __init__(self, directory: str | Path | None = None) -> None:
        """初始化控制器。

        `directory` 非空时以它为持久化根目录（通常为宿主 `.agent/steering/`），
        目录按需创建；为空时所有状态只活在内存，供单测/嵌入式调用使用。
        """
        self._queues: dict[str, list[SteeringCommand]] = {}
        # thread -> 暂停标记所属的 run_id（旧格式可能为空串）。
        self._paused: dict[str, str] = {}
        # thread -> 当前 run_id。落盘后，跨进程的 `agent steer` 也能把指令
        # 绑定到正在运行的那一轮，而不是靠“写的时候刚好在跑”猜。
        self._run_ids: dict[str, str] = {}
        self._directory = Path(directory) if directory else None
        self._loaded: set[str] = set()
        # 每 thread 最近一次看到的文件状态；未变化时跳过整文件读取。
        self._disk_state: dict[str, tuple[int, int] | None] = {}
        self._lock = threading.Lock()
        if self._directory is not None:
            self._directory.mkdir(parents=True, exist_ok=True)

    # ---------------- 持久化 ----------------

    def _path(self, thread_id: str) -> Path:
        """thread 对应的落盘文件；用 sha1 摘要避免文件名含特殊字符。"""
        assert self._directory is not None
        digest = hashlib.sha1(thread_id.encode("utf-8")).hexdigest()[:24]
        return self._directory / f"{digest}.json"

    @staticmethod
    def _file_state(path: Path) -> tuple[int, int] | None:
        """文件 (mtime_ns, size) 快照；文件不存在返回 None。"""
        try:
            stat = path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def _file_lock(self, thread_id: str) -> FileLock | NullLock:
        """跨进程文件锁；纯内存模式退化为空锁。"""
        if self._directory is None:
            return NullLock()
        path = self._path(thread_id)
        return FileLock(path.with_suffix(path.suffix + ".lock"))

    def _drop_thread_state(self, thread_id: str) -> None:
        """丢弃某 thread 的全部内存状态（队列、暂停、run_id）。"""
        self._queues.pop(thread_id, None)
        self._paused.pop(thread_id, None)
        self._run_ids.pop(thread_id, None)

    @staticmethod
    def _load_commands(payload: dict) -> list[SteeringCommand]:
        """从落盘 payload 恢复指令列表；单条非法则跳过、不整体失败。"""
        commands: list[SteeringCommand] = []
        for item in payload.get("commands") or []:
            try:
                commands.append(SteeringCommand(**item))
            except (TypeError, ValueError):
                continue
        return commands

    def _apply_loaded_payload(self, thread_id: str, payload: dict) -> None:
        """把磁盘 payload 覆盖到内存；thread_id 不匹配直接忽略（防串档）。"""
        if str(payload.get("thread_id", "")) != thread_id:
            return
        commands = self._load_commands(payload)
        if commands:
            self._queues[thread_id] = commands
        else:
            self._queues.pop(thread_id, None)
        active_run = str(payload.get("run_id") or "")
        if active_run:
            self._run_ids[thread_id] = active_run
        else:
            self._run_ids.pop(thread_id, None)
        if payload.get("paused"):
            self._paused[thread_id] = str(
                payload.get("paused_run_id") or active_run
            )
        else:
            self._paused.pop(thread_id, None)

    def _ensure_loaded(self, thread_id: str, *, force: bool = False) -> None:
        """从磁盘刷新该 thread 的状态。

        文件内容变化后重新读：这样另一个进程（例如 `agent steer`）写入的
        指令能被正在运行的 agent 在下一个边界看到。未变化时只做一次 stat；
        scheduler 的取消轮询会高频调用这里，整文件读取没有必要。

        `force=True` 用于写操作：拿到文件锁后必须重读，才能把别的进程刚写的
        指令合并进来，而不是用本地旧快照覆盖掉它。
        """
        if self._directory is None:
            return
        path = self._path(thread_id)
        state = self._file_state(path)
        if (
            not force
            and thread_id in self._loaded
            and self._disk_state.get(thread_id) == state
        ):
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # 文件被删除（clear 或从未写过）：同步清掉内存里的旧状态。
            if thread_id in self._loaded:
                self._drop_thread_state(thread_id)
            self._loaded.add(thread_id)
            self._disk_state[thread_id] = None
            return
        except (OSError, json.JSONDecodeError):
            self._loaded.add(thread_id)
            self._disk_state[thread_id] = state
            return

        self._loaded.add(thread_id)
        self._disk_state[thread_id] = state
        self._apply_loaded_payload(thread_id, payload)

    def _persist(self, thread_id: str) -> None:
        """把某 thread 的状态原子落盘（临时文件 + os.replace）。

        无任何状态时删除落盘文件并清空磁盘快照。持久化失败被吞掉：内存队列
        仍然可用，不能因为磁盘问题拖垮当前进程。
        调用方需已持有该 thread 的文件锁，避免与其它进程互相覆盖。
        """
        if self._directory is None:
            return
        path = self._path(thread_id)
        commands = self._queues.get(thread_id) or []
        paused = thread_id in self._paused
        active_run = self._run_ids.get(thread_id) or ""
        if not commands and not paused and not active_run:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            self._disk_state[thread_id] = None
            return
        payload = {
            "thread_id": thread_id,
            "run_id": active_run,
            "paused": paused,
            "paused_run_id": self._paused.get(thread_id, ""),
            "commands": [asdict(command) for command in commands],
        }
        temp = path.with_suffix(".json.tmp")
        try:
            temp.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(temp, path)
            self._disk_state[thread_id] = self._file_state(path)
        except OSError:
            # 持久化失败不能拖垮当前进程；内存队列仍然可用。
            try:
                temp.unlink()
            except OSError:
                pass

    # ---------------- run 生命周期 ----------------

    def begin_run(self, thread_id: str, run_id: str) -> list[SteeringCommand]:
        """开始新 run：只保留属于该 run 的指令，返回被丢弃的陈旧指令。

        resume 不走这里 —— 它要继续消费挂起前那一轮的指令。全新 run 用新的
        run_id，因此旧 run 的 add/replan 与未绑定 run 的遗留指令都会被清掉，
        但清理结果会返回给 runtime 落审计，不再静默消失。
        """
        with self._lock, self._file_lock(thread_id):
            self._ensure_loaded(thread_id, force=True)
            commands = self._queues.get(thread_id, [])
            kept = [item for item in commands if item.run_id == run_id]
            stale = [item for item in commands if item.run_id != run_id]
            if kept:
                self._queues[thread_id] = kept
            else:
                self._queues.pop(thread_id, None)
            self._run_ids[thread_id] = run_id
            self._paused.pop(thread_id, None)
            self._persist(thread_id)
            return stale

    def active_run_id(self, thread_id: str) -> str:
        """返回该 thread 当前绑定的 run_id；无则空串。"""
        with self._lock:
            self._ensure_loaded(thread_id)
            return self._run_ids.get(thread_id, "")

    # ---------------- 队列 ----------------

    def submit(self, thread_id: str, command: SteeringCommand) -> None:
        """把一条指令入队并落盘。

        入队前强制重读磁盘以合并其它进程刚写入的指令；若当前有活跃 run 且
        指令未绑定 run_id，则自动补上（CLI/TUI/Web 无需感知 run_id）。
        """
        with self._lock, self._file_lock(thread_id):
            self._ensure_loaded(thread_id, force=True)
            active_run = self._run_ids.get(thread_id) or ""
            if active_run and not command.run_id:
                # CLI/TUI/Web 都不需要知道 run_id；宿主在入队时补上。
                command = replace(command, run_id=active_run)
            self._queues.setdefault(thread_id, []).append(command)
            self._persist(thread_id)

    def peek(self, thread_id: str) -> list[SteeringCommand]:
        """看一眼但不消费（返回副本）。worker 的取消轮询用这个。"""
        with self._lock:
            self._ensure_loaded(thread_id)
            return list(self._queues.get(thread_id) or ())

    def consume(self, thread_id: str) -> list[SteeringCommand]:
        """取走当前全部指令并落盘清空。节点恢复后重跑时只会看到新指令。"""
        with self._lock, self._file_lock(thread_id):
            self._ensure_loaded(thread_id, force=True)
            commands = self._queues.pop(thread_id, [])
            self._persist(thread_id)
            return commands

    def requeue(self, thread_id: str, commands: list[SteeringCommand]) -> None:
        """把这一批里**尚未处理**的指令放回队首，保持原顺序。

        pause 会 `interrupt()`，节点恢复时从头重跑；先消费再回填，避免
        同一条 pause 让节点无限挂起，也避免同批的 add/replan 丢失。
        """
        if not commands:
            return
        with self._lock, self._file_lock(thread_id):
            self._ensure_loaded(thread_id, force=True)
            queue = self._queues.setdefault(thread_id, [])
            queue[:0] = list(commands)
            self._persist(thread_id)

    def cancel_requested(self, thread_id: str) -> bool:
        """是否有未消费的 cancel。非破坏性，worker 每轮都可以问。"""
        return any(
            command.action == "cancel" for command in self.peek(thread_id)
        )

    def mark_paused(self, thread_id: str) -> None:
        """标记该 thread 为暂停，并记录所属 run_id 供跨进程恢复判断。"""
        with self._lock, self._file_lock(thread_id):
            self._ensure_loaded(thread_id, force=True)
            self._paused[thread_id] = self._run_ids.get(thread_id, "")
            self._persist(thread_id)

    def clear_paused(self, thread_id: str) -> None:
        """清除暂停标记并落盘。"""
        with self._lock, self._file_lock(thread_id):
            self._ensure_loaded(thread_id, force=True)
            self._paused.pop(thread_id, None)
            self._persist(thread_id)

    def is_paused(self, thread_id: str) -> bool:
        """该 thread 是否处于暂停中。"""
        with self._lock:
            self._ensure_loaded(thread_id)
            return thread_id in self._paused

    def clear(self, thread_id: str) -> list[SteeringCommand]:
        """一轮结束时清空，返回被丢弃的指令供调用方落审计。"""
        with self._lock, self._file_lock(thread_id):
            self._ensure_loaded(thread_id, force=True)
            removed = self._queues.pop(thread_id, [])
            self._paused.pop(thread_id, None)
            self._run_ids.pop(thread_id, None)
            self._loaded.add(thread_id)
            self._persist(thread_id)
            return removed
