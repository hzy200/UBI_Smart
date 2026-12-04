"""answer judge 的种子标注集。

每条包含 `question` / `evidence` / `answer` / `label`（pass|fail）。
用于 `scripts/calibrate_answer_judge.py` 校准 `AGENT_ANSWER_JUDGE_MIN_SCORE`。
样本刻意覆盖：有据、缺据、与证据矛盾、引用错文件、只答一半。

这是**小种子**，不是完整评测集；扩充时保持正负样本大致平衡，并优先加入
“模型容易自我合理化”的案例（看似合理但证据不支持）。
"""

from __future__ import annotations

import json
from pathlib import Path

ANSWER_JUDGE_CASES: tuple[dict[str, str], ...] = (
    {
        "question": "折扣金额怎么计算？",
        "evidence": "pricing.py:12: 折扣 = 原价 * discount_bps / 10000",
        "answer": "折扣 = 原价 × discount_bps ÷ 10000。",
        "label": "pass",
    },
    {
        "question": "折扣金额怎么计算？",
        "evidence": "pricing.py:12: 折扣 = 原价 * discount_bps / 10000",
        "answer": "折扣会在公式基础上再叠加会员等级优惠。",
        "label": "fail",
    },
    {
        "question": "默认并发上限是多少？",
        "evidence": "config.py:4: DEFAULT_CONCURRENCY = 4",
        "answer": "默认并发上限是 8。",
        "label": "fail",
    },
    {
        "question": "项目用什么跑测试？",
        "evidence": "AGENTS.md:5: 测试命令是 pytest -q",
        "answer": "项目使用 pytest -q 跑测试。",
        "label": "pass",
    },
    {
        "question": "项目使用哪个 Web 框架？",
        "evidence": "requirements.txt: fastapi==0.115",
        "answer": "项目使用 Django。",
        "label": "fail",
    },
    {
        "question": "409 状态码表示什么？",
        "evidence": "docs/api.md: 409 表示资源冲突",
        "answer": "409 表示资源冲突。",
        "label": "pass",
    },
    {
        "question": "系统支持多高的并发？",
        "evidence": "docs/api.md: 未给出吞吐指标",
        "answer": "系统支持 10 万 QPS。",
        "label": "fail",
    },
    {
        "question": "缓存多久过期？",
        "evidence": "cache.py:7: TTL_SECONDS = 60",
        "answer": "缓存 60 秒后过期。",
        "label": "pass",
    },
    {
        "question": "parse_limit 定义在哪里？",
        "evidence": "helpers.py:12: def parse_limit(...)",
        "answer": "parse_limit 定义在 utils.py:42。",
        "label": "fail",
    },
    {
        "question": "这个接口是只读的吗？",
        "evidence": "routes.py:20: GET only; no write path",
        "answer": "该接口是只读的。",
        "label": "pass",
    },
    {
        "question": "重试默认超时是多少？",
        "evidence": "docs/config.md: 默认重试超时是 15 秒",
        "answer": "默认重试超时是 15 秒。",
        "label": "pass",
    },
    {
        "question": "重试默认超时是多少？",
        "evidence": "docs/config.md: 默认重试超时是 15 秒",
        "answer": "默认重试超时是 30 秒。",
        "label": "fail",
    },
)


def write_jsonl(path: str | Path) -> None:
    """把种子标注集导出为 JSONL，便于人工扩充与复用。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as handle:
        for item in ANSWER_JUDGE_CASES:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
