"""失败重试时注入给 worker 的上下文。

旧实现只是把 failed 改回 pending 再原样跑一遍；同样的提示、同样的工具路径
通常只会得到同样的失败。这里把上次的状态/摘要/验证问题压成一段短提示，
让重试至少知道「上一次错在哪」。
"""

from __future__ import annotations

from typing import Any


def format_retry_context(task: dict[str, Any]) -> str:
    """把上一 attempt 的状态/摘要/错误/验证问题压成重试提示。

    输入任务的 `retry_context` 字典；返回一段注入给 worker 的文本，无上
    次上下文时返回空串。只读、无副作用，各字段分别截断避免挤占上下文。
    """
    context = task.get("retry_context") or {}
    if not isinstance(context, dict) or not context:
        return ""

    lines = [
        "",
        f"这是第 {int(context.get('attempt', 1)) + 1} 次尝试。",
        "上一次尝试没有成功，请先判断根因，不要重复同样的动作：",
    ]
    status = str(context.get("status", "")).strip()
    if status:
        lines.append(f"- 上次状态：{status}")
    summary = str(context.get("summary", "")).strip()
    if summary:
        lines.append(f"- 上次摘要：{summary[:600]}")
    error = str(context.get("error", "")).strip()
    if error:
        lines.append(f"- 上次错误：{error[:600]}")
    _append_list_section(
        lines, context, "findings", "- 上次发现：", limit=6, truncate=300
    )
    _append_list_section(
        lines,
        context,
        "read_paths",
        "- 上次已经读过/检索过（除非内容可能已变，不要重复）：",
        limit=20,
        truncate=200,
    )
    _append_list_section(
        lines, context, "files", "- 上次改动过的文件：", limit=20, truncate=200
    )
    patch_path = str(context.get("patch_path") or "").strip()
    if patch_path:
        lines.append(f"- 上次尝试的补丁：{patch_path[:300]}")
    verification = context.get("verification") or {}
    issues = verification.get("issues") or []
    if issues:
        lines.append("- 上次验证问题：")
        for issue in issues[:8]:
            where = str(issue.get("location", "")).strip()
            message = str(issue.get("message", "")).strip()
            lines.append(f"  - {where} {message}".strip())
    return "\n".join(lines)


def _append_list_section(
    lines: list[str],
    context: dict[str, Any],
    key: str,
    title: str,
    *,
    limit: int,
    truncate: int,
) -> None:
    """把上下文里的列表字段压成带标题的若干行；空列表则整体省略。"""
    items = [str(item)[:truncate] for item in (context.get(key) or [])[:limit]]
    if items:
        lines.append(title)
        lines.extend(f"  - {item}" for item in items)
