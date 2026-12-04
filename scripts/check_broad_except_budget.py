"""宽泛异常捕获（BLE001）存量棘轮：只许下降。

`except Exception` 会把可恢复错误之外的一切都吞掉，逐条修是单独工程；
但放任增长，新代码会继续静默掩盖失败。这里把带 `# noqa: BLE001` 的存量
按文件记进预算，CI 只卡"不许变多"：修一处就用 `--update` 下调。

预算只针对 `src/`（产品代码）；`tests/` 不参与。

用法：
    python scripts/check_broad_except_budget.py            # CI：增长即失败
    python scripts/check_broad_except_budget.py --update   # 修完后下调预算
    python scripts/check_broad_except_budget.py --update --force  # 确需新增
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
BUDGET_PATH = Path(__file__).resolve().parent / "broad_except_budget.json"
_NOQA = re.compile(r"noqa:\s*BLE001\b")


def _count_file(path: Path) -> int:
    """统计单个文件里带 ``# noqa: BLE001`` 的注释行数。

    优先用 ``tokenize`` 只认真实注释（避免把字符串字面量里的同名字样算进去）；
    词法失败时退回逐行正则，宁可多算也不漏算。
    """
    text = path.read_text(encoding="utf-8")
    count = 0
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        for token in tokens:
            if token.type == tokenize.COMMENT and _NOQA.search(token.string):
                count += 1
    except (tokenize.TokenError, IndentationError):
        # 语法不完整时退回文本扫描，宁可多算也不漏算。
        count = sum(1 for line in text.splitlines() if _NOQA.search(line))
    return count


def _counts() -> dict[str, int]:
    """遍历 ``src/`` 下所有 .py，返回「相对路径 -> BLE001 计数」（仅非零项）。"""
    counts: dict[str, int] = {}
    for path in sorted(SRC.rglob("*.py")):
        count = _count_file(path)
        if count:
            counts[path.relative_to(ROOT).as_posix()] = count
    return counts


def _load_budget() -> dict:
    """读取预算文件；缺失或损坏时返回空字典（首次生成预算视为零存量）。"""
    try:
        return json.loads(BUDGET_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def main(argv: list[str] | None = None) -> int:
    """棘轮入口：预算超标返回 1，未增长返回 0。

    ``--update`` 按现状重写预算；若新总数高于旧预算且未加 ``--force``，
    则拒绝抬高并返回 1（"只降不升"）。``--force`` 仅用于确需新增时。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true")
    parser.add_argument(
        "--force",
        action="store_true",
        help="允许 --update 抬高资产（确需新增宽泛 except 时用，并在 PR 说明）",
    )
    args = parser.parse_args(argv)

    per_file = _counts()
    total = sum(per_file.values())

    if args.update:
        budget = _load_budget()
        old_total = int(budget.get("total") or 0)
        if BUDGET_PATH.is_file() and total > old_total and not args.force:
            print(
                f"拒绝抬高 BLE001 预算：{total} > {old_total}"
                "（确需新增请加 --force 并在 PR 说明）"
            )
            return 1
        BUDGET_PATH.write_text(
            json.dumps(
                {"total": total, "files": per_file},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"已更新 {BUDGET_PATH.name}：total={total}")
        return 0

    budget = _load_budget()
    limit = int(budget.get("total") or 0)
    if total <= limit:
        print(f"BLE001 存量未增长：{total} / 预算 {limit}")
        return 0

    old = {
        str(name): int(value)
        for name, value in (budget.get("files") or {}).items()
    }
    grown = {
        name: count - old.get(name, 0)
        for name, count in per_file.items()
        if count > old.get(name, 0)
    }
    print(f"BLE001 存量增长：{total} > 预算 {limit}")
    for name, delta in sorted(grown.items()):
        print(f"  +{delta} {name}")
    print(
        "\n新代码不要用宽泛 except；确有必要时先说明理由，再对必要文件"
        "用 `--update --force` 抬高预算。"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
