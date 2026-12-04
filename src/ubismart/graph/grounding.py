"""最终答复的确定性证据检查。

不调用模型：从本轮工具调用/结果、worker handoff、用户原话与 stale_paths
收集“见过的路径/任务”，再检查答复里的 `path:line` 与任务引用。
找不到证据的引用只在末尾追加“未验证”提示，不删改模型原文。
"""

from __future__ import annotations

import re
from typing import Any

from langchain_core.messages import ToolMessage

from ubismart.protocol.messages import text_of

# 从答复/工具结果里识别“像引用”的片段；全部是纯正则，不访问文件系统。
_FILE_REF_RE = re.compile(
    r"(?<![\w/.-])"
    r"((?:[\w.-]+/)*[\w.-]+\.(?:py|pyi|ts|tsx|js|jsx|go|rs|java|kt|"
    r"c|h|cpp|hpp|md|json|toml|yaml|yml|sh))"
    r"(?::(\d+))?"
)
_TEST_REF_RE = re.compile(r"([\w./-]+\.py)::([\w\[\]{},.:-]+)")
_TASK_REF_RE = re.compile(
    r"(?:任务|task)\s*[`\"']?([A-Za-z][A-Za-z0-9_-]{0,40})"
)
_URL_RE = re.compile(r"https?://\S+")
_ALREADY_NOTED = "未验证引用："
_MAX_REPORTED = 5


def _normalize_path(value: Any) -> str:
    """把路径文本归一成用于比对的形式。

    去掉包裹的引号/括号/中文标点，反斜杠转正斜杠，去掉前导 `./` 与末尾 `/`；
    非以 `/` 开头且含冒号时截断到首个冒号之前（去掉 `:line`）。只做字符串
    规整，不访问文件系统。
    """
    text = str(value or "").strip().strip("`\"'()[]{}，。；;,")
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.split(":", 1)[0] if ":" in text and not text.startswith("/") else text
    return text.rstrip("/")


def _add_path(paths: set[str], value: Any) -> None:
    """归一后非空则加入证据集合（空值/纯标点直接忽略）。"""
    text = _normalize_path(value)
    if text:
        paths.add(text)


def collect_evidence(state: dict[str, Any]) -> tuple[set[str], set[str]]:
    """返回 `(见过的路径, 知道的 task id)`。"""
    paths: set[str] = set()
    tasks: set[str] = set()
    for message in state.get("messages") or []:
        for call in getattr(message, "tool_calls", None) or []:
            args = call.get("args") or {}
            for key in ("path", "file", "target"):
                _add_path(paths, args.get(key))
        if isinstance(message, ToolMessage):
            content = text_of(message)
            for match in _FILE_REF_RE.finditer(content):
                _add_path(paths, match.group(1))
            for match in _TEST_REF_RE.finditer(content):
                _add_path(paths, match.group(1))
    # 用户原话里点名的路径不算“幻觉”。
    for message in state.get("messages") or []:
        if getattr(message, "type", "") == "human":
            for match in _FILE_REF_RE.finditer(text_of(message)):
                _add_path(paths, match.group(1))
    handoff = state.get("orchestration_handoff") or {}
    for task in handoff.get("tasks") or []:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("task_id") or "").strip()
        if task_id:
            tasks.add(task_id)
        for path in task.get("files") or []:
            _add_path(paths, path)
        for source in task.get("sources") or []:
            if isinstance(source, dict):
                _add_path(paths, source.get("path"))
    for path in state.get("stale_paths") or []:
        _add_path(paths, path)
    return paths, tasks


def _covered(path: str, evidence: set[str]) -> bool:
    """判断引用路径是否被证据覆盖。

    精确命中即可；否则允许一端是另一端的路径后缀（`a/b.py` 与 `b.py` 互认），
    以容忍绝对/相对路径混用。这是展示口径，不做安全判定。
    """
    if path in evidence:
        return True
    return any(
        item.endswith("/" + path) or path.endswith("/" + item)
        for item in evidence
    )


def _answer_refs(
    answer: str, state: dict[str, Any]
) -> list[tuple[str, bool]]:
    """枚举答复中的引用，返回 `(展示文本, 是否有证据)`。

    去重按展示文本；`check_answer` 与 `answer_evidence` 共用这一份正则逻辑，
    避免展示口径与计数口径漂移。
    """
    text = _URL_RE.sub("", str(answer or ""))
    paths, tasks = collect_evidence(state)
    refs: list[tuple[str, bool]] = []
    seen: set[str] = set()

    def _push(shown: str, covered: bool) -> None:
        """去重后追加一条（展示文本, 是否有证据）。"""
        if shown in seen:
            return
        seen.add(shown)
        refs.append((shown, covered))

    for match in _FILE_REF_RE.finditer(text):
        # `tests/a.py::test_x` 交给下面的 test 正则处理，避免重复报告。
        if text[match.end() : match.end() + 2] == "::":
            continue
        raw = _normalize_path(match.group(1))
        if raw:
            _push(match.group(0).strip(), _covered(raw, paths))
    for match in _TEST_REF_RE.finditer(text):
        raw = _normalize_path(match.group(1))
        if raw:
            _push(match.group(0).strip(), _covered(raw, paths))
    if tasks:
        for match in _TASK_REF_RE.finditer(text):
            task_id = str(match.group(1)).strip()
            # 只报告像任务 id 的引用，避免把 “task manager” 之类误判。
            if task_id and any(char.isdigit() for char in task_id):
                _push(f"任务 {task_id}", task_id in tasks)
    return refs


def check_answer(
    answer: str, state: dict[str, Any]
) -> list[str]:
    """返回答复中找不到证据的路径/任务引用（去重、限量展示）。"""
    return [
        shown for shown, covered in _answer_refs(answer, state) if not covered
    ][:_MAX_REPORTED]


def answer_evidence(answer: str, state: dict[str, Any]) -> tuple[int, int]:
    """返回 `(引用总数, 无证据引用数)`，均按展示文本去重。

    与 `check_answer` 的区别：这里**不**受 `_MAX_REPORTED` 展示上限影响，
    供指标统计使用；展示仍由 `grounding_note` 负责截断。
    """
    refs = _answer_refs(answer, state)
    return len(refs), sum(1 for _, covered in refs if not covered)


def grounding_note(answer: str, state: dict[str, Any]) -> str:
    """生成确定性的“未验证引用”提示；没有问题时返回空串。"""
    if not str(answer or "").strip() or _ALREADY_NOTED in str(answer):
        return ""
    unverified = check_answer(answer, state)
    if not unverified:
        return ""
    shown = "、".join(unverified)
    return (
        f"\n\n未验证引用：{shown}。"
        "这些路径/任务未在本轮工具结果或编排交接中找到证据，"
        "请以实际代码为准。"
    )
