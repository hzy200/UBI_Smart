"""answer judge 阈值校准（手动）。

两种输入：
1. 预计算分数：JSONL 每行 `{"score": 0-100, "label": "pass|fail"}`；
2. 原始案例：`{"question","evidence","answer","label"}`，需要 API Key 调模型打分。

输出使 F1 最大的阈值，可写入 `AGENT_ANSWER_JUDGE_MIN_SCORE`。
用法：
    python scripts/calibrate_answer_judge.py --dataset seed
    python scripts/calibrate_answer_judge.py --input samples.jsonl
    python scripts/calibrate_answer_judge.py --write-template samples.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests" / "eval"))

from ubismart.config import get_settings  # noqa: E402
from ubismart.graph.answer_checks import judge_answer  # noqa: E402
from ubismart.knowledge.judge_calibration import (  # noqa: E402
    calibrate_threshold,
)


def _parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="", help="标注 JSONL")
    parser.add_argument(
        "--dataset",
        choices=["seed"],
        default="",
        help="使用内置种子标注集（tests/eval/answer_judge_dataset.py）",
    )
    parser.add_argument(
        "--write-template",
        default="",
        help="导出种子标注集为 JSONL 后退出",
    )
    parser.add_argument("--output", default="", help="把结果写入 JSON")
    parser.add_argument(
        "--limit", type=int, default=0, help="只校准前 N 条（0 = 全部）"
    )
    return parser


def _load_rows(path: str) -> list[dict]:
    """读取 JSONL；坏行跳过，不阻断其余样本。"""
    rows: list[dict] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                rows.append(item)
    return rows


def _load_dataset(name: str) -> list[dict]:
    """加载内置种子标注集。"""
    if name == "seed":
        from answer_judge_dataset import ANSWER_JUDGE_CASES

        return [dict(item) for item in ANSWER_JUDGE_CASES]
    return []


async def _score_rows(rows: list[dict]) -> list[dict]:
    """给每行打分：已有 score 直接用，否则调用模型 judge。"""
    if all(
        isinstance(row.get("score"), (int, float)) for row in rows
    ):
        return [
            {"score": int(row["score"]), "label": row.get("label")}
            for row in rows
        ]
    from ubismart.llm.deepseek import build_llm

    settings = get_settings()
    llm = build_llm(settings, streaming=False)
    results = await asyncio.gather(
        *(
            judge_answer(
                llm,
                str(row.get("answer", "")),
                str(row.get("evidence", "")),
                None,
                question=str(row.get("question", "")),
                attempts=2,
            )
            for row in rows
        )
    )
    return [
        {
            "score": int(item.get("score", 0) or 0),
            "label": rows[index].get("label"),
        }
        for index, item in enumerate(results)
    ]


def main() -> int:
    """CLI 入口：导出模板、打分并校准阈值。"""
    args = _parser().parse_args()
    if args.write_template:
        from answer_judge_dataset import write_jsonl

        write_jsonl(args.write_template)
        print(f"已导出种子标注集：{args.write_template}")
        return 0

    rows: list[dict] = []
    if args.dataset:
        rows = _load_dataset(args.dataset)
    elif args.input:
        rows = _load_rows(args.input)
    else:
        print("需要 --input 或 --dataset seed", file=sys.stderr)
        return 2
    if args.limit > 0:
        rows = rows[: args.limit]
    if not rows:
        print("没有可校准的样本", file=sys.stderr)
        return 2

    scored = asyncio.run(_score_rows(rows))
    result = calibrate_threshold(scored)
    result["recommended_env"] = {
        "AGENT_ANSWER_JUDGE_MIN_SCORE": str(result.get("threshold", 0))
    }
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
