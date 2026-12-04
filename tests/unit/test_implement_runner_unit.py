"""implement worker 的单元覆盖：不依赖真实 WSL/git。

真实 worktree/patch 路径由 `tests/integration/test_implement_worker.py`（-m wsl）
守着；这里用假 sandbox / 假工具覆盖规划、预算、取消、验证与结果组装分支。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from ubismart.config import Settings
from ubismart.orchestrator import implement as implement_module
from ubismart.orchestrator.implement import make_implement_runner
from ubismart.sandbox.wsl_exec import ExecResult
from ubismart.tools.artifacts import pack


class _FakeSandbox:
    """记录被调用命令并统一返回成功的假沙箱，便于断言编排发出的 git 命令。"""
    def __init__(self) -> None:
        """初始化命令记录列表。"""
        self.commands: list[str] = []

    def run(self, command: str, *, cwd: str | None = None) -> ExecResult:
        """记录命令并以成功结果返回，模拟干净的宿主侧执行。"""
        self.commands.append(command)
        return ExecResult(
            command=command, exit_code=0, stdout="", stderr="", duration_ms=0
        )


class _FakeTool:
    """可配置返回值或抛错的可调用工具桩，模拟 `invoke` 行为。"""
    def __init__(
        self,
        name: str = "file_edit",
        result: Any = None,
        error: Exception | None = None,
    ) -> None:
        """保存工具名、默认成功产物与待抛出的异常。"""
        self.name = name
        self.result = result if result is not None else pack("ok", {"ok": True})
        self.error = error

    def invoke(self, args: dict[str, Any], config: Any) -> str:
        """有预设异常时抛出，否则返回打包产物字符串。"""
        if self.error is not None:
            raise self.error
        return self.result


class _LLM:
    """按顺序回放预设响应的假模型，支持 bind_tools 与异步调用。"""
    def __init__(self, responses: list[Any]) -> None:
        """保存响应队列并初始化工具与消息记录。"""
        self.responses = list(responses)
        self.tools: list[Any] = []
        self.messages: list[Any] = []

    def bind_tools(self, tools: list[Any]) -> _LLM:
        """记录绑定的工具列表并返回自身以支持链式调用。"""
        self.tools = tools
        return self

    async def ainvoke(self, messages: list[Any], config: Any = None) -> Any:
        """记录消息并弹出一条响应；若该响应是异常则抛出。"""
        self.messages = messages
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class _Verification:
    """验证结果的轻量桩，提供 `model_dump` 以匹配真实接口。"""
    def __init__(
        self,
        status: str = "ok",
        summary: str = "ok",
        issues: list[dict[str, str]] | None = None,
    ) -> None:
        """保存状态、摘要与问题列表。"""
        self.status = status
        self.summary = summary
        self.issues = issues or []

    def model_dump(self) -> dict[str, Any]:
        """输出与真实验证结果同构的字典，附带空输出尾巴。"""
        return {
            "status": self.status,
            "summary": self.summary,
            "issues": self.issues,
            "output_tail": "",
        }


def _tool_call(name: str = "file_edit", call_id: str = "c1") -> AIMessage:
    """构造只包含一次工具调用的 AIMessage，供 worker 解析。"""
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": name,
                "args": {"path": "app/x.py"},
                "id": call_id,
            }
        ],
    )


def _settings(**overrides: Any) -> Settings:
    """构造带测试默认值的 Settings，避免读取 .env 或探测环境。"""
    return Settings(
        _env_file=None,
        deepseek_api_key="sk-test",
        audit_dir="/tmp/audit",
        checkpoint_path=":memory:",
        wsl_workspace="/tmp/ws",
        **overrides,
    )


@pytest.fixture
def env(monkeypatch):
    """fixture：搭好假沙箱与全部 monkeypatch，返回可变的共享状态。"""
    sandbox = _FakeSandbox()
    state = {
        "changed": ["app/x.py"],
        "verification": [_Verification()],
        "patch": "/ws/.agent/patches/t.patch",
        "peer": False,
        "verification_calls": 0,
        "tool": _FakeTool(),
    }

    monkeypatch.setattr(implement_module, "build_tools", lambda *a, **k: [state["tool"]])
    monkeypatch.setattr(
        implement_module,
        "_git_ready",
        lambda sandbox, root, **kwargs: (True, ""),
    )
    monkeypatch.setattr(
        implement_module,
        "_changed_files",
        lambda sandbox, worktree, *args: list(state["changed"]),
    )
    monkeypatch.setattr(
        implement_module, "_impacted_tests", lambda sandbox, worktree, changed: []
    )
    monkeypatch.setattr(
        implement_module,
        "_make_patch",
        lambda sandbox, worktree, root, task_id, *args: state["patch"],
    )
    monkeypatch.setattr(
        implement_module, "_peer_dependency_failure", lambda *a, **k: state["peer"]
    )

    def fake_verify(*args: Any, **kwargs: Any) -> _Verification:
        """按队列返回验证结果；队列多于一条时消费，最后一条复用。"""
        state["verification_calls"] += 1
        queue = state["verification"]
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    monkeypatch.setattr(implement_module, "run_verification", fake_verify)
    from ubismart.agents import tool_loop as tool_loop_module

    monkeypatch.setattr(
        tool_loop_module, "retry_async", lambda fn, **kwargs: fn()
    )
    return sandbox, state


def _runner(env, responses: list[Any], **settings_kwargs: Any):
    """用给定假沙箱与假模型及覆盖项组装一个 implement runner。"""
    sandbox, state = env
    state.setdefault("tool", _FakeTool())
    settings = _settings(**settings_kwargs)
    return make_implement_runner(
        llm=_LLM(responses),  # type: ignore[arg-type]
        sandbox=sandbox,  # type: ignore[arg-type]
        root="/ws",
        settings=settings,
    )


def _task(**overrides: Any) -> dict[str, Any]:
    """构造最小的 implement 任务字典，允许测试覆盖字段。"""
    task = {
        "id": "implement-1",
        "role": "implement",
        "goal": "改示例",
        "write_scope": ["app"],
    }
    task.update(overrides)
    return task


def test_worker_messages_include_acceptance() -> None:
    """验证 worker 提示消息里带上验收标准，模型才能据此实现。"""
    messages = implement_module._build_worker_messages(
        task={
            "id": "t1",
            "goal": "改功能",
            "acceptance": ["测试通过"],
        },
        worktree="/ws/wt",
        scopes=["app"],
        max_rounds=3,
        memories=None,
        instructions="",
        parent_request="x",
        session_brief="",
        repo_map="",
        retry_note="",
    )

    assert "验收标准" in messages[1].content
    assert "测试通过" in messages[1].content


def test_missing_write_scope_fails(env) -> None:
    """write_scope 为空时直接失败，不允许无范围地改文件。"""
    runner = _runner(env, [])
    result = asyncio.run(runner(_task(write_scope=[]), parent_request="x"))
    assert result.status == "failed"
    assert "write_scope" in result.summary


def test_retry_attempt_uses_its_own_worktree(env) -> None:
    """重试轮次使用带 attempt 的独立 worktree，避免复用脏工作树。"""
    sandbox, _state = env
    runner = _runner(env, [AIMessage(content="完成")])
    asyncio.run(runner(_task(attempt=2), parent_request="x"))
    expected = implement_module._worktree_id("implement-1", 2)
    assert any(expected in command for command in sandbox.commands), sandbox.commands
    assert expected != implement_module._worktree_id("implement-1", 1)


def test_retry_patch_is_applied_in_the_new_worktree(env, monkeypatch) -> None:
    """重试时先把上一版补丁在新 worktree 中 check 再应用。"""
    sandbox, _state = env
    from ubismart.orchestrator import merge as merge_module

    monkeypatch.setattr(
        merge_module,
        "_patch_paths",
        lambda sandbox, patch_path, root: (["app/x.py"], ""),
    )
    runner = _runner(env, [AIMessage(content="完成")])

    result = asyncio.run(
        runner(
            _task(
                attempt=2,
                retry_context={
                    "patch_path": "/ws/.agent/patches/prev.patch"
                },
            ),
            parent_request="x",
        )
    )

    assert result.status == "success"
    assert any(
        "git apply --check /ws/.agent/patches/prev.patch" in command
        for command in sandbox.commands
    )
    assert any(
        command.startswith("git apply /ws/.agent/patches/prev.patch")
        for command in sandbox.commands
    )


def test_git_not_ready_fails(env, monkeypatch) -> None:
    """git 未就绪（如工作区脏）应失败并原样透出原因。"""
    monkeypatch.setattr(
        implement_module,
        "_git_ready",
        lambda sandbox, root, **kwargs: (False, "工作区脏"),
    )
    runner = _runner(env, [])
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert result.status == "failed"
    assert result.summary == "工作区脏"


def test_worktree_creation_failure_fails(env, monkeypatch) -> None:
    """worktree 创建失败要失败，并仍走清理移除路径。"""
    sandbox, state = env
    state["tool"] = _FakeTool()

    class _Broken(_FakeSandbox):
        """让 `git worktree add` 失败的假沙箱，其余命令正常。"""
        def run(self, command: str, *, cwd: str | None = None) -> ExecResult:
            """记录命令；worktree add 返回非零以模拟创建失败。"""
            self.commands.append(command)
            ok = not command.startswith("git worktree add")
            return ExecResult(
                command=command,
                exit_code=0 if ok else 1,
                stdout="",
                stderr="" if ok else "cannot create",
                duration_ms=0,
            )

    broken = _Broken()
    settings = _settings()
    runner = make_implement_runner(
        llm=_LLM([]),  # type: ignore[arg-type]
        sandbox=broken,  # type: ignore[arg-type]
        root="/ws",
        settings=settings,
    )
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert result.status == "failed"
    assert "创建 worktree 失败" in result.summary
    # 创建失败也要走清理路径。
    assert any("worktree remove" in cmd for cmd in broken.commands)


def test_success_path_builds_full_result(env) -> None:
    """成功路径应汇总文件、补丁、工具调用、预算与 worktree 生命周期。"""
    runner = _runner(env, [_tool_call(), AIMessage(content="完成")])
    (sandbox, _) = env
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert result.status == "success"
    assert result.files == ["app/x.py"]
    assert result.patch_path == "/ws/.agent/patches/t.patch"
    assert result.tool_calls and result.tool_calls[0]["name"] == "file_edit"
    assert result.budget_used["tool_calls"] == 1
    assert any("worktree add" in cmd for cmd in sandbox.commands)
    assert any("worktree remove" in cmd for cmd in sandbox.commands)


def test_unknown_tool_and_tool_exception_are_recorded(env) -> None:
    """未知工具与工具异常都记为失败的调用，且保留调用名。"""
    sandbox, state = env
    state["tool"] = _FakeTool(error=RuntimeError("tool blew up"))
    response = AIMessage(
        content="",
        tool_calls=[
            {"name": "nope", "args": {}, "id": "c0"},
            {"name": "file_edit", "args": {"path": "app/x.py"}, "id": "c1"},
        ],
    )
    runner = _runner(env, [response, AIMessage(content="done")])
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert [call["ok"] for call in result.tool_calls] == [False, False]
    assert [call["name"] for call in result.tool_calls] == ["nope", "file_edit"]


def test_scope_violation_fails_and_is_reported(env) -> None:
    """改到 write_scope 之外时失败，并上报越界文件与 finding。"""
    sandbox, state = env
    state["changed"] = ["outside/x.py"]
    state["tool"] = _FakeTool(
        result=pack("rejected", {"ok": True, "rejected": True, "path": "outside/x.py"})
    )
    runner = _runner(env, [_tool_call(), AIMessage(content="done")])
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert result.status == "failed"
    assert "write_scope 外" in result.error
    assert result.scope_violations == ["outside/x.py"]
    assert any("越界修改" in item for item in result.findings)


def test_no_changes_fails(env) -> None:
    """没有任何文件改动视为失败，防止空跑当成功。"""
    _, state = env
    state["changed"] = []
    runner = _runner(env, [_tool_call(), AIMessage(content="done")])
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert result.status == "failed"
    assert "没有产生任何文件改动" in result.error


def test_empty_patch_fails(env) -> None:
    """补丁为空时失败，说明无法交付可合并结果。"""
    _, state = env
    state["patch"] = ""
    runner = _runner(env, [_tool_call(), AIMessage(content="done")])
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert result.status == "failed"
    assert "无法生成补丁" in result.error


def test_verification_failure_triggers_a_second_attempt(env) -> None:
    """验证失败且允许修复时，应发起第二轮并最终成功。"""
    sandbox, state = env
    state["verification"] = [
        _Verification(status="failed", summary="boom"),
        _Verification(status="ok", summary="fixed"),
    ]
    runner = _runner(
        env,
        [_tool_call(), AIMessage(content="done")],
        orchestrator_worker_repairs=1,
    )
    result = asyncio.run(
        runner(_task(max_rounds=1), parent_request="x")
    )
    assert result.status == "success"
    assert state["verification_calls"] == 2


def test_peer_dependency_failure_stops_as_partial(env) -> None:
    """同伴依赖缺失导致验证失败时标记 partial 并附提示。"""
    _, state = env
    state["peer"] = True
    state["verification"] = [_Verification(status="failed", summary="missing module")]
    runner = _runner(env, [_tool_call(), AIMessage(content="done")])
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert result.status == "partial"
    assert result.verification.get("peer_dependency") is True
    assert "主 agent" in result.verification.get("note", "")


def test_token_budget_exhaustion_sets_error(env) -> None:
    """token 预算耗尽时置错误，并保留已消耗的输入 token。"""
    response = AIMessage(
        content="",
        usage_metadata={
            "input_tokens": 10,
            "output_tokens": 10,
            "total_tokens": 20,
        },
        tool_calls=[],
    )
    runner = _runner(env, [response], orchestrator_task_tokens=5)
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert "token 预算" in result.error
    assert result.input_tokens == 10


def test_cancel_before_first_round_returns_cancelled(env) -> None:
    """首轮前收到取消应返回 cancelled，且清理 worktree、无产物。"""
    sandbox, state = env
    state["tool"] = _FakeTool()
    runner = _runner(env, [])
    result = asyncio.run(
        runner(_task(), parent_request="x", cancel=lambda: True)
    )
    assert result.status == "cancelled"
    assert result.patch_path == ""
    assert result.files == []
    assert any("worktree remove" in cmd for cmd in sandbox.commands)


def test_cancel_after_loop_marks_cancelled(env) -> None:
    """循环结束后检测到取消也标记 cancelled。"""
    calls = {"n": 0}

    def cancel() -> bool:
        """前两次返回 False、之后返回 True，模拟延迟取消。"""
        calls["n"] += 1
        return calls["n"] > 1

    runner = _runner(env, [AIMessage(content="done")])
    result = asyncio.run(
        runner(_task(), parent_request="x", cancel=cancel)
    )
    assert result.status == "cancelled"


def test_llm_exception_becomes_failure(env) -> None:
    """模型调用异常应转成失败并携带异常信息。"""
    _, state = env
    state["changed"] = []
    runner = _runner(env, [RuntimeError("provider down")])
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert result.status == "failed"
    assert "provider down" in result.error


def test_timeout_is_marked(env) -> None:
    """模型响应超时标记 timed_out 并写明超时。"""
    _, state = env
    state["changed"] = []

    class _Slow:
        """故意慢响应的假模型，用于触发 worker 超时。"""
        def bind_tools(self, tools):
            """忽略工具直接返回自身。"""
            return self

        async def ainvoke(self, messages, config=None):
            """睡过超时时间后再返回，触发超时分支。"""
            await asyncio.sleep(2)
            return AIMessage(content="late")

    settings = _settings(orchestrator_worker_timeout=1)
    runner = make_implement_runner(
        llm=_Slow(),  # type: ignore[arg-type]
        sandbox=env[0],  # type: ignore[arg-type]
        root="/ws",
        settings=settings,
    )
    result = asyncio.run(runner(_task(), parent_request="x"))
    assert result.timed_out is True
    assert "超时" in result.error


def test_sequential_task_seeds_worktree_and_uses_baseline(env, monkeypatch) -> None:
    """顺序任务从工作区 seed 出基线，并用该基线做 diff。"""
    seen: dict[str, Any] = {}

    def fake_ready(sandbox, root, **kwargs):  # noqa: ANN001
        """记录 git 就绪参数并报告允许脏路径。"""
        seen["ready"] = kwargs
        return True, ""

    def fake_seed(sandbox, root, worktree, task_id, settings):  # noqa: ANN001
        """记录 seed 调用并返回固定的基线 sha 与文件。"""
        seen["seed"] = (worktree, task_id)
        return True, "", "tree-sha", ["a.py"], 123

    def fake_changed(sandbox, worktree, base_ref="HEAD"):  # noqa: ANN001
        """记录 diff 基线并返回固定改动文件。"""
        seen["changed_base"] = base_ref
        return ["app/x.py"]

    def fake_patch(sandbox, worktree, root, task_id, base_ref="HEAD"):  # noqa: ANN001
        """记录补丁基线并返回固定补丁路径。"""
        seen["patch_base"] = base_ref
        return "/ws/.agent/patches/t.patch"

    monkeypatch.setattr(implement_module, "_git_ready", fake_ready)
    monkeypatch.setattr(implement_module, "_seed_worktree", fake_seed)
    monkeypatch.setattr(implement_module, "_changed_files", fake_changed)
    monkeypatch.setattr(implement_module, "_make_patch", fake_patch)
    runner = _runner(env, [_tool_call(), AIMessage(content="完成")])

    result = asyncio.run(
        runner(
            _task(
                stage=1,
                seed_from_workspace=True,
                baseline_paths=["a.py"],
            ),
            parent_request="x",
        )
    )

    assert result.status == "success"
    assert seen["ready"]["allow_dirty_paths"] == {"a.py"}
    assert seen["seed"][1] == "implement-1"
    assert seen["changed_base"] == "tree-sha"
    assert seen["patch_base"] == "tree-sha"
    assert result.seed_files == ["a.py"]
    assert result.seed_bytes == 123


def test_worktree_base_skips_seed_and_uses_the_sha(env, monkeypatch) -> None:
    """给定 worktree_base 时跳过 seed，直接用该 sha 作基线。"""
    seen: dict[str, Any] = {}

    def fake_ready(sandbox, root, **kwargs):  # noqa: ANN001
        """记录 git 就绪参数并报告允许脏工作区。"""
        seen["ready"] = kwargs
        return True, ""

    def fake_seed(*_args, **_kwargs):  # noqa: ANN001
        """断言 base commit 模式不应再调用 seed。"""
        raise AssertionError("base commit 模式不应再 seed")

    def fake_changed(sandbox, worktree, base_ref="HEAD"):  # noqa: ANN001
        """记录 diff 基线。"""
        seen["changed_base"] = base_ref
        return ["app/x.py"]

    def fake_patch(
        sandbox, worktree, root, task_id, base_ref="HEAD"
    ):  # noqa: ANN001
        """记录补丁基线。"""
        seen["patch_base"] = base_ref
        return "/ws/.agent/patches/t.patch"

    monkeypatch.setattr(implement_module, "_git_ready", fake_ready)
    monkeypatch.setattr(implement_module, "_seed_worktree", fake_seed)
    monkeypatch.setattr(implement_module, "_changed_files", fake_changed)
    monkeypatch.setattr(implement_module, "_make_patch", fake_patch)
    runner = _runner(env, [_tool_call(), AIMessage(content="完成")])

    result = asyncio.run(
        runner(
            _task(worktree_base="base-sha"),
            parent_request="x",
        )
    )

    assert result.status == "success"
    assert seen["ready"]["allow_dirty"] is True
    assert seen["changed_base"] == "base-sha"
    assert seen["patch_base"] == "base-sha"
    assert any("base-sha" in command for command in env[0].commands)


def test_seed_failure_fails_closed(env, monkeypatch) -> None:
    """seed 失败时失败关闭，不继续执行。"""
    def fake_seed(sandbox, root, worktree, task_id, settings):  # noqa: ANN001
        """返回 seed 失败结果。"""
        return False, "seed 失败", "", [], 0

    monkeypatch.setattr(implement_module, "_seed_worktree", fake_seed)
    runner = _runner(env, [_tool_call(), AIMessage(content="完成")])

    result = asyncio.run(
        runner(
            _task(stage=1, seed_from_workspace=True, baseline_paths=["a.py"]),
            parent_request="x",
        )
    )

    assert result.status == "failed"
    assert "seed 失败" in result.summary


def test_create_seed_commit_parses_commit_and_counts_files(
    monkeypatch,
) -> None:
    """验证 seed commit 解析 COMMIT/TREE 并统计已跟踪与未跟踪文件。"""
    def fake_host_run(sandbox, command, **kwargs):  # noqa: ANN001
        """按命令类型返回构造好的 stdout。"""
        if "commit-tree" in command:
            stdout = "COMMIT=base-sha\nTREE=tree-sha\n"
        elif command.startswith("git diff --name-only"):
            stdout = "a.py\0"
        elif command.startswith("git ls-files"):
            stdout = "new.txt\0"
        else:  # pragma: no cover - 不应走到这里
            stdout = ""
        return ExecResult(
            command=command,
            exit_code=0,
            stdout=stdout,
            stderr="",
            duration_ms=0,
        )

    monkeypatch.setattr(implement_module, "host_run", fake_host_run)

    error, _unused, commit, files, size = (
        implement_module._create_seed_commit(
            object(),  # type: ignore[arg-type]
            "/ws",
            "",
            _settings(),
        )
    )

    assert error == ""
    assert commit == "base-sha"
    assert files == ["a.py", "new.txt"]
    assert size == 0


def test_create_seed_commit_can_update_incrementally(monkeypatch) -> None:
    """增量 seed 基于旧基线 read-tree 并只 add/diff 指定路径。"""
    commands: list[str] = []

    def fake_host_run(sandbox, command, **kwargs):  # noqa: ANN001
        """记录命令并返回 commit-tree 结果。"""
        commands.append(command)
        if "commit-tree" in command:
            return ExecResult(
                command=command,
                exit_code=0,
                stdout="COMMIT=new-base\n",
                stderr="",
                duration_ms=0,
            )
        return ExecResult(
            command=command,
            exit_code=0,
            stdout="",
            stderr="",
            duration_ms=0,
        )

    monkeypatch.setattr(implement_module, "host_run", fake_host_run)

    error, _unused, commit, _files, _size = (
        implement_module._create_seed_commit(
            object(),  # type: ignore[arg-type]
            "/ws",
            "",
            _settings(),
            base_ref="old-base",
            paths=["app/a.py"],
        )
    )

    assert error == ""
    assert commit == "new-base"
    script = commands[0]
    assert "git read-tree old-base" in script
    assert "git add -A -- app/a.py" in script
    assert "git diff --binary old-base -- app/a.py" in script
    assert "git diff --name-only -z old-base -- app/a.py" in commands[1]


def test_create_seed_commit_enforces_the_file_limit(monkeypatch) -> None:
    """seed 文件数超过上限时报错且不产生 commit。"""
    def fake_host_run(sandbox, command, **kwargs):  # noqa: ANN001
        """返回两个文件以触发上限检查。"""
        if "commit-tree" in command:
            stdout = "COMMIT=base-sha\n"
        elif command.startswith("git diff --name-only"):
            stdout = "a.py\0b.py\0"
        elif command.startswith("git ls-files"):
            stdout = ""
        else:
            stdout = ""
        return ExecResult(
            command=command,
            exit_code=0,
            stdout=stdout,
            stderr="",
            duration_ms=0,
        )

    monkeypatch.setattr(implement_module, "host_run", fake_host_run)

    error, _unused, commit, _files, _size = (
        implement_module._create_seed_commit(
            object(),  # type: ignore[arg-type]
            "/ws",
            "",
            _settings(orchestrator_seed_max_files=1),
        )
    )

    assert "超过上限" in error
    assert commit == ""


def test_seed_worktree_builds_patch_and_records_baseline(monkeypatch) -> None:
    """seed worktree 应生成补丁、写盘并记录基线与文件统计。"""
    written: dict[str, bytes] = {}

    class _FakeFs:
        """只记录写入内容的假文件系统。"""
        def __init__(self, *args: Any) -> None:
            """忽略构造参数。"""
            pass

        def write_bytes(self, path: str, data: bytes) -> int:
            """记录路径与字节并返回长度。"""
            written[path] = data
            return len(data)

    def fake_host_run(sandbox, command, **kwargs):  # noqa: ANN001
        """按命令类型返回 diff/tree 输出，模拟 seed 各步骤。"""
        stdout = ""
        exit_code = 0
        if command.startswith("git diff --binary HEAD"):
            stdout = "diff --git a/a.py b/a.py\n"
        elif command.startswith("git diff --name-only"):
            stdout = "a.py\0"
        elif command.startswith("git ls-files"):
            stdout = "new.txt\0"
        elif command.startswith("git diff --no-index"):
            stdout = "new file diff\n"
            exit_code = 1
        elif command.startswith("git write-tree"):
            stdout = "tree-sha\n"
        return ExecResult(
            command=command,
            exit_code=exit_code,
            stdout=stdout,
            stderr="",
            duration_ms=0,
        )

    monkeypatch.setattr(implement_module, "SandboxFs", _FakeFs)
    monkeypatch.setattr(implement_module, "host_run", fake_host_run)

    ok, error, base_ref, seed_files, seed_bytes = (
        implement_module._seed_worktree(
            object(),  # type: ignore[arg-type]
            "/ws",
            "/ws/.agent/worktrees/t1",
            "t1",
            _settings(),
        )
    )

    assert ok is True
    assert error == ""
    assert base_ref == "tree-sha"
    assert seed_files == ["a.py", "new.txt"]
    assert seed_bytes > 0
    patch = b"".join(written.values())
    assert b"diff --git a/a.py b/a.py" in patch
    assert b"new file diff" in patch


def test_seed_worktree_fails_when_untracked_limit_is_exceeded(monkeypatch) -> None:
    """未跟踪文件超过上限时 seed 失败并清空基线。"""
    def fake_host_run(sandbox, command, **kwargs):  # noqa: ANN001
        """返回一个未跟踪文件以触发上限。"""
        stdout = "new.txt\0" if command.startswith("git ls-files") else ""
        return ExecResult(
            command=command,
            exit_code=0,
            stdout=stdout,
            stderr="",
            duration_ms=0,
        )

    monkeypatch.setattr(implement_module, "host_run", fake_host_run)

    ok, error, base_ref, seed_files, seed_bytes = (
        implement_module._seed_worktree(
            object(),  # type: ignore[arg-type]
            "/ws",
            "/ws/.agent/worktrees/t1",
            "t1",
            _settings(orchestrator_seed_max_files=0),
        )
    )

    assert ok is False
    assert "超过上限" in error
    assert base_ref == ""
    assert seed_files == []
    assert seed_bytes == 0
