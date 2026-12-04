"""汇总 long 评测 baseline 的逐任务 trace，并标出可解释的异常。

只读脚本：不调用模型、不碰沙箱。它回答的是“这份通过率背后，任务到底
卡在哪”——worker 状态、任务图、重试/重规划、验证三态、缓存与预算。

用法：
    python scripts/analyze_long_trace.py
    python scripts/analyze_long_trace.py tests/eval/baseline_long.json
    python scripts/analyze_long_trace.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

DEFAULT_BASELINE = Path("tests/eval/baseline_long.json")


def _rate(row: dict[str, Any]) -> str:
    """计算缓存命中率并格式化成百分比字符串；缺少命中/未命中数据时返回 ``n/a``。"""
    hit = row.get("cache_hit_tokens")
    miss = row.get("cache_miss_tokens")
    if hit is None or miss is None:
        return "n/a"
    total = int(hit) + int(miss)
    return f"{int(hit) / total:.1%}" if total else "n/a"


def _runs_of(payload: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """把 baseline payload 统一成「多轮、每轮若干任务」的结构。

    兼容两种格式：``per_run``（多轮重复）与扁平的 ``tasks``（单轮）；
    两种都不存在时返回空列表，让上层安全地输出空报告。
    """
    per_run = payload.get("per_run")
    if isinstance(per_run, list) and per_run and isinstance(per_run[0], list):
        return [list(run) for run in per_run]
    tasks = payload.get("tasks")
    return [list(tasks)] if isinstance(tasks, list) else []


def _anomalies(row: dict[str, Any]) -> list[str]:
    """依据单行 trace 的字段给出可疑信号标签（步骤过少、零写入、超预算等）。

    标签只用于人工定位，不参与判定；每条规则都对应一类"通过率之外，
    任务可能没真正完成"的症状。
    """
    out: list[str] = []
    if int(row.get("steps") or 0) <= 1:
        out.append("steps<=1")
    if int(row.get("writes") or 0) == 0:
        out.append("zero-writes")
    if row.get("budget_exceeded"):
        out.append("budget-exceeded")
    if not (row.get("verifications") or {}):
        out.append("no-verification")
    test_statuses = (row.get("worker_statuses_by_role") or {}).get("test") or {}
    if int(test_statuses.get("failed") or 0) > 0:
        out.append("test-worker-failed")
    if any(item.get("timed_out") for item in (row.get("worker_outcomes") or [])):
        out.append("worker-timeout")
    if not row.get("scenario"):
        out.append("scenario-missing")
    if row.get("write_expected") and not row.get("code_dirty"):
        out.append("write-expected-no-code-dirty")
    if row.get("budget_abort"):
        out.append("budget-abort")
    if row.get("empty_step_nudged"):
        out.append("empty-step-nudged")
    if "plan_kinds" in row and not (row.get("plan_kinds") or []):
        out.append("plan-kinds-missing")
    return out


def _task_graph_lines(graph: dict[str, Any]) -> list[str]:
    """把任务图渲染成若干缩进行：先一行汇总，再逐个任务列状态与依赖。"""
    tasks = graph.get("tasks") or []
    if not tasks:
        return []
    lines = [
        "    任务图: "
        + f"{len(tasks)} 任务 / {graph.get('edges', 0)} 依赖 / "
        + f"stage={graph.get('stages') or []}"
        + (" / degraded" if graph.get("degraded") else "")
    ]
    for item in tasks:
        lines.append(
            "      - "
            f"{item.get('id')} [{item.get('role')}] stage={item.get('stage')} "
            f"status={item.get('status') or '?'} "
            f"attempts={item.get('attempts', 0)} "
            f"deps={item.get('depends_on') or []}"
        )
    return lines


def _outcome_lines(row: dict[str, Any], limit: int) -> list[str]:
    """渲染 worker 结果摘要，超过 ``limit`` 条时折叠成一行计数。"""
    outcomes = row.get("worker_outcomes") or []
    lines: list[str] = []
    for item in outcomes[:limit]:
        summary = str(item.get("summary") or "").replace("\n", " ")
        merge = str(item.get("merge_error") or "").replace("\n", " ")
        extra = f" merge_error={merge[:120]}" if merge else ""
        lines.append(
            "      worker "
            f"{item.get('task_id')} [{item.get('role')}] "
            f"status={item.get('status')} attempt={item.get('attempt')} "
            f"timed_out={bool(item.get('timed_out'))}{extra}"
        )
        if summary:
            lines.append(f"        summary: {summary[:160]}")
    if len(outcomes) > limit:
        lines.append(f"      ... 另有 {len(outcomes) - limit} 条 worker 记录")
    return lines


def analyze(payload: dict[str, Any], *, max_outcomes: int = 5) -> dict[str, Any]:
    """聚合多轮 trace：逐轮汇总任务指标，并统计异常计数与跨轮不稳定任务。

    ``max_outcomes`` 控制每个任务保留的 worker 明细条数。返回可直接
    序列化为 JSON 的报告字典（``render`` 也消费同一结构）。
    """
    runs = _runs_of(payload)
    task_ids = [str(task.get("id")) for run in runs for task in run]
    unique_ids = list(dict.fromkeys(task_ids))
    flips: dict[str, list[str]] = {task_id: [] for task_id in unique_ids}
    anomaly_counts: dict[str, int] = {}
    report_runs: list[dict[str, Any]] = []

    for index, run in enumerate(runs, start=1):
        tasks: list[dict[str, Any]] = []
        for row in run:
            task_id = str(row.get("id") or "?")
            flags = _anomalies(row)
            for flag in flags:
                anomaly_counts[flag] = anomaly_counts.get(flag, 0) + 1
            if task_id in flips:
                flips[task_id].append(str(row.get("verdict") or ""))
            tasks.append(
                {
                    "id": task_id,
                    "verdict": row.get("verdict"),
                    "scenario": row.get("scenario"),
                    "workflow": row.get("workflow"),
                    "steps": row.get("steps"),
                    "writes": row.get("writes"),
                    "replans": row.get("replans"),
                    "approvals": row.get("approvals"),
                    "verifications": row.get("verifications"),
                    "worker_statuses": row.get("worker_statuses"),
                    "worker_roles": row.get("worker_roles"),
                    "worker_retries": row.get("worker_retries"),
                    "tokens": row.get("input_tokens"),
                    "cache_hit_rate": _rate(row),
                    "budget_exceeded": row.get("budget_exceeded"),
                    "plan_kinds": row.get("plan_kinds") or [],
                    "write_expected": bool(row.get("write_expected")),
                    "file_dirty": bool(row.get("file_dirty")),
                    "code_dirty": bool(row.get("code_dirty")),
                    "empty_step_nudged": bool(row.get("empty_step_nudged")),
                    "budget_abort": row.get("budget_abort") or {},
                    "anomalies": flags,
                    "task_graph": row.get("task_graph") or {},
                    "worker_outcomes": (row.get("worker_outcomes") or [])[
                        :max_outcomes
                    ],
                }
            )
        report_runs.append({"run": index, "tasks": tasks})

    flaky = {
        task_id: verdicts
        for task_id, verdicts in flips.items()
        if len(set(verdicts)) > 1
    }
    return {
        "suite": payload.get("suite"),
        "recorded_at": payload.get("recorded_at"),
        "model": payload.get("model"),
        "git_commit": payload.get("git_commit"),
        "pass_rate": payload.get("pass_rate"),
        "noise": payload.get("noise"),
        "runs": report_runs,
        "flaky_tasks": flaky,
        "anomaly_counts": dict(sorted(anomaly_counts.items())),
    }


def render(report: dict[str, Any], *, max_outcomes: int = 5) -> str:
    """把 ``analyze`` 的报告渲染成人类可读的纯文本（逐轮任务、worker、异常）。"""
    lines = [
        f"long trace: suite={report.get('suite')} "
        f"pass_rate={report.get('pass_rate')} "
        f"model={report.get('model')} commit={report.get('git_commit')}",
    ]
    noise = report.get("noise") or {}
    if noise:
        lines.append(
            "波动: "
            f"repeats={noise.get('repeats')} "
            f"spread={noise.get('spread')} "
            f"flipped={noise.get('flipped')} "
            f"per_run={noise.get('pass_rate_per_run')}"
        )
    for run in report.get("runs") or []:
        lines.append("")
        lines.append(f"== run {run['run']} ==")
        for row in run.get("tasks") or []:
            lines.append(
                f"  {row['id']} verdict={row['verdict']} "
                f"scenario={row.get('scenario') or '?'} "
                f"workflow={row.get('workflow') or '-'} "
                f"steps={row.get('steps')} writes={row.get('writes')} "
                f"replans={row.get('replans')} approvals={row.get('approvals')} "
                f"verifications={row.get('verifications') or {}} "
                f"cache={row.get('cache_hit_rate')}"
            )
            lines.append(
                "    worker_statuses="
                f"{row.get('worker_statuses') or {}} "
                f"roles={row.get('worker_roles') or {}} "
                f"retries={row.get('worker_retries')}"
            )
            lines.append(
                "    plan_kinds="
                f"{row.get('plan_kinds') or []} "
                f"file_dirty={bool(row.get('file_dirty'))} "
                f"code_dirty={bool(row.get('code_dirty'))} "
                f"write_expected={bool(row.get('write_expected'))} "
                f"empty_step_nudged={bool(row.get('empty_step_nudged'))}"
            )
            if row.get("budget_abort"):
                lines.append(
                    "    budget_abort="
                    + json.dumps(row["budget_abort"], ensure_ascii=False)[:300]
                )
            lines.extend(_task_graph_lines(row.get("task_graph") or {}))
            lines.extend(_outcome_lines(row, max_outcomes))
            if row.get("anomalies"):
                lines.append("    [!] " + ", ".join(row["anomalies"]))
    lines.append("")
    if report.get("flaky_tasks"):
        lines.append("跨轮不稳定任务:")
        for task_id, verdicts in report["flaky_tasks"].items():
            lines.append(f"  - {task_id}: {verdicts}")
    else:
        lines.append("跨轮不稳定任务: 无")
    lines.append("异常计数: " + json.dumps(report.get("anomaly_counts") or {}, ensure_ascii=False))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：读取 baseline JSON，输出文本或 ``--json`` 报告。

    基线路径读不到或不是合法 JSON 时返回 2；成功返回 0。
    """
    # Windows 控制台可能是 GBK；trace 里出现无法编码的字符时降级替换，
    # 不能因为一行摘要让分析脚本崩掉。
    with suppress(Exception):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "baseline",
        nargs="?",
        default=str(DEFAULT_BASELINE),
        help="baseline JSON 路径（默认 tests/eval/baseline_long.json）",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    parser.add_argument(
        "--max-outcomes", type=int, default=5, help="每个任务展示的 worker 记录上限"
    )
    args = parser.parse_args(argv)

    path = Path(args.baseline)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"无法读取 {path}: {exc}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        print(f"{path} 不是合法 JSON: {exc}", file=sys.stderr)
        return 2

    report = analyze(payload, max_outcomes=max(1, args.max_outcomes))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render(report, max_outcomes=max(1, args.max_outcomes)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
