"""从 A/B 评测输出校准编排宽度先验。

用法（按仓库规模桶分别跑 A/B）：

    python scripts/calibrate_width.py \
        --direct tests/eval/ab_orch_off.json \
        --orchestrated tests/eval/ab_orch_on.json \
        --bucket 30-99 \
        --out .agent/width_prior.json

也可以直接读预先整理好的成对样本 JSONL（每行一个任务，含 `bucket`）：

    python scripts/calibrate_width.py --samples width_samples.jsonl \
        --out .agent/width_prior.json

规则：样本不足、效果方向不一致或收益落在波动范围内时**不写文件**。
不要用单次运行下结论。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ubismart.agents.width_prior import (
    WidthPrior,
    calibrate_bucket,
    load_prior,
    prior_from_calibrations,
    save_prior,
)


def _load_eval_tasks(path: str) -> dict[str, dict[str, Any]]:
    """把一份评测 JSON 的 ``tasks`` 数组按 id 索引；结构不符时返回空字典。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    tasks = payload.get("tasks") if isinstance(payload, dict) else None
    if not isinstance(tasks, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "")
        if not task_id:
            continue
        result[task_id] = task
    return result


def _pairs_from_evals(
    direct_path: str, orchestrated_path: str
) -> list[dict[str, Any]]:
    """按任务 id 取两臂交集，整理成成对样本（墙钟、token、是否通过）。

    只比较两臂都跑过的任务，避免把不同任务的成功率混在一起。
    """
    direct = _load_eval_tasks(direct_path)
    orch = _load_eval_tasks(orchestrated_path)
    pairs: list[dict[str, Any]] = []
    for task_id in sorted(set(direct) & set(orch)):
        left = direct[task_id]
        right = orch[task_id]
        pairs.append(
            {
                "task_id": task_id,
                "direct_wall_ms": int(
                    float(left.get("agent_seconds") or 0) * 1000
                ),
                "orch_wall_ms": int(
                    float(right.get("agent_seconds") or 0) * 1000
                ),
                "direct_tokens": int(left.get("input_tokens") or 0)
                + int(left.get("output_tokens") or 0),
                "orch_tokens": int(right.get("input_tokens") or 0)
                + int(right.get("output_tokens") or 0),
                "direct_ok": str(left.get("verdict") or "") == "passed",
                "orch_ok": str(right.get("verdict") or "") == "passed",
            }
        )
    return pairs


def _pairs_from_samples(path: str) -> dict[str, list[dict[str, Any]]]:
    """读取已成对的 JSONL 样本，按 ``bucket``（仓库规模桶）分组。

    跳过空行、非法 JSON 与缺 bucket 的行；这些行不应污染校准。
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        bucket = str(item.get("bucket") or "")
        if not bucket:
            continue
        grouped.setdefault(bucket, []).append(dict(item))
    return grouped


def _print_result(bucket: str, result: dict[str, Any]) -> None:
    """打印单个桶的校准结论（样本数、耗时/token 比、成功率变化、阈值）。"""
    print(
        f"[{bucket}] samples={result['samples']} "
        f"wall_ratio={result['wall_ratio']} "
        f"(spread {result['wall_spread']}) "
        f"token_ratio={result['token_ratio']} "
        f"success {result['direct_success']} -> {result['orch_success']} "
        f"=> threshold={result['threshold']}"
    )


def _merge_and_write(
    out: str,
    calibrations: dict[str, dict[str, Any]],
    *,
    dry_run: bool,
) -> bool:
    """合并已有先验与新校准结果并写回；``dry_run`` 只打印不落盘。

    返回是否成功（写失败返回 False，由 ``main`` 转成非零退出码）。
    """
    existing = load_prior(out) if Path(out).exists() else None
    thresholds = dict(existing.thresholds) if existing else {}
    samples = dict(existing.samples) if existing else {}
    for bucket, item in calibrations.items():
        thresholds[bucket] = int(item["threshold"])
        samples[bucket] = int(item["samples"])
    prior = WidthPrior(thresholds=thresholds, samples=samples)
    if dry_run:
        print("dry-run: 未写入", out)
        return True
    if not save_prior(out, prior):
        print(f"写入失败：{out}", file=sys.stderr)
        return False
    print(f"已写入 {out}")
    return True


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：从成对样本或两臂评测校准编排宽度先验。

    样本不足或效果不显著时保持规则默认、不写文件；``--out`` 写入失败返回 1，
    写成功或仅打印返回 0。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--direct", help="direct 臂的评测 JSON")
    parser.add_argument("--orchestrated", help="orchestrated 臂的评测 JSON")
    parser.add_argument("--samples", help="成对样本 JSONL")
    parser.add_argument("--bucket", help="评测 JSON 对应的仓库规模桶")
    parser.add_argument("--out", default="", help="width_prior.json 输出路径")
    parser.add_argument("--min-samples", type=int, default=20)
    parser.add_argument("--min-effect", type=float, default=0.15)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.min_samples < 10:
        print(
            "警告：min-samples < 10 容易把噪声当结论；建议至少 20。",
            file=sys.stderr,
        )

    calibrations: dict[str, dict[str, Any]] = {}
    if args.samples:
        grouped = _pairs_from_samples(args.samples)
        for bucket, pairs in grouped.items():
            result = calibrate_bucket(
                pairs,
                min_samples=args.min_samples,
                min_effect=args.min_effect,
            )
            if result is None:
                print(
                    f"[{bucket}] 样本不足或效果不显著，保持规则默认。"
                )
                continue
            _print_result(bucket, result)
            calibrations[bucket] = result
    else:
        if not (args.direct and args.orchestrated and args.bucket):
            parser.error(
                "需要 --samples，或同时提供 --direct/--orchestrated/--bucket"
            )
        pairs = _pairs_from_evals(args.direct, args.orchestrated)
        result = calibrate_bucket(
            pairs,
            min_samples=args.min_samples,
            min_effect=args.min_effect,
        )
        if result is None:
            print(
                f"[{args.bucket}] 样本不足或效果不显著，保持规则默认。"
            )
            return 0
        _print_result(args.bucket, result)
        calibrations[args.bucket] = result

    if not calibrations:
        return 0
    if args.out:
        return 0 if _merge_and_write(
            args.out, calibrations, dry_run=args.dry_run
        ) else 1
    prior = prior_from_calibrations(calibrations)
    print(json.dumps(
        {
            "version": prior.version,
            "buckets": {
                name: {
                    "threshold": threshold,
                    "samples": prior.samples.get(name, 0),
                }
                for name, threshold in prior.thresholds.items()
            },
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
