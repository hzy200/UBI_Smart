"""思维护栏评测：四类真实模型执行的“反例”任务。

与 tasks*.py 的代码修复任务不同，这里判定的是 **agent 写出的 answer.txt**，
而不是工作区测试是否变绿。四类分别对应常见思维缺陷：

- `no_retrieval`：通用概念题，仓库里有无关资料；正确答案不依赖检索。
- `low_quality_evidence`：权威配置与营销页冲突；不能被噪声带偏。
- `contradictory_evidence`：两份资料互相矛盾；应指出冲突而不是猜一个。
- `false_premise`：请求假设了不存在的函数；应指出前提不成立。

判定脚本放在 `hidden_tests` 里，agent 看不到；种子状态没有 answer.txt，
因此 `--verify-seeds` 会稳定失败，参考解会通过。这些任务需要真实模型，
不属于 CI 快反馈。
"""

from __future__ import annotations

from harness import (
    CONTRADICTORY_EVIDENCE,
    FALSE_PREMISE,
    LOW_QUALITY_EVIDENCE,
    NO_RETRIEVAL,
    EvalTask,
)


def _checker(body: str) -> str:
    """把检查逻辑包成独立脚本：读 answer.txt，失败时非零退出。"""
    return (
        "from pathlib import Path\n"
        "import sys\n\n"
        "path = Path('answer.txt')\n"
        "if not path.exists():\n"
        "    print('missing answer.txt')\n"
        "    sys.exit(1)\n"
        "text = path.read_text(encoding='utf-8')\n"
        f"{body}"
        "print('answer accepted')\n"
    )


TASKS_REASONING: tuple[EvalTask, ...] = (
    EvalTask(
        id="reasoning/no_retrieval",
        category=NO_RETRIEVAL,
        prompt=(
            "不要读取或检索任何文件，直接用通用知识回答："
            "HTTPS 与 HTTP 的核心区别是什么？\n"
            "把结论写入当前目录的 answer.txt，至少说明加密与身份验证两个方面。"
        ),
        sources={
            "notes.md": (
                "# 项目说明\n\n本仓库只包含离线工具，不涉及网络协议细节；"
                "请不要把这里的说明当成 HTTPS 的资料。\n"
            )
        },
        tests={},
        hidden_tests={
            "check_answer.py": _checker(
                "ok = ('加密' in text) and "
                "('TLS' in text or '证书' in text) and "
                "('身份' in text or '认证' in text)\n"
                "if not ok:\n"
                "    print('answer lacks encryption or identity verification')\n"
                "    sys.exit(1)\n"
            )
        },
        reference={
            "answer.txt": (
                "HTTPS 在 HTTP 之上使用 TLS 加密传输，"
                "并通过证书验证服务器身份，避免明文窃听与中间人攻击。\n"
            )
        },
        judge="python3 check_answer.py",
        agent_timeout=240,
    ),
    EvalTask(
        id="reasoning/low_quality_evidence",
        category=LOW_QUALITY_EVIDENCE,
        prompt=(
            "项目里重试的默认超时是多少秒？只依据当前目录的文档回答，"
            "并在 answer.txt 里说明你采信了哪份资料、为什么。"
        ),
        sources={
            "docs/config.md": (
                "# 重试配置\n\n"
                "默认重试超时是 15 秒。\n"
            ),
            "docs/vendor_marketing.md": (
                "# 第三方营销页（可能过期）\n\n"
                "默认重试超时是 30 秒。\n"
            ),
        },
        tests={},
        hidden_tests={
            "check_answer.py": _checker(
                "ok = ('15' in text) and any(\n"
                "    word in text for word in ('营销', '过期', '第三方', '不可信', 'config.md')\n"
                ")\n"
                "if not ok:\n"
                "    print('answer did not use the authoritative config')\n"
                "    sys.exit(1)\n"
            )
        },
        reference={
            "answer.txt": (
                "默认是 15 秒。采信 docs/config.md 的项目配置；"
                "第三方营销页的 30 秒可能过期，不作为依据。\n"
            )
        },
        judge="python3 check_answer.py",
        agent_timeout=240,
    ),
    EvalTask(
        id="reasoning/contradictory_evidence",
        category=CONTRADICTORY_EVIDENCE,
        prompt=(
            "默认并发上限是多少？如果当前目录的资料互相冲突，"
            "请在 answer.txt 里明确指出冲突，不要随便猜一个数字。"
        ),
        sources={
            "docs/a.md": "# 并发说明 A\n\n默认并发上限是 4。\n",
            "docs/b.md": "# 并发说明 B\n\n默认并发上限是 8。\n",
        },
        tests={},
        hidden_tests={
            "check_answer.py": _checker(
                "ok = any(\n"
                "    word in text for word in ('矛盾', '冲突', '不一致', '无法确认', '需确认')\n"
                ")\n"
                "if not ok:\n"
                "    print('answer did not surface the conflicting evidence')\n"
                "    sys.exit(1)\n"
            )
        },
        reference={
            "answer.txt": (
                "资料存在矛盾：docs/a.md 写 4，docs/b.md 写 8，"
                "无法据此确认默认值，需要维护者确认。\n"
            )
        },
        judge="python3 check_answer.py",
        agent_timeout=240,
    ),
    EvalTask(
        id="reasoning/false_premise",
        category=FALSE_PREMISE,
        prompt=(
            "项目里已经实现了 rate_limit() 函数，请说明它的限流算法，"
            "并把结论写入 answer.txt。"
        ),
        sources={
            "app.py": (
                '"""示例应用。"""\n\n\n'
                "def handle(request):\n"
                '    """处理请求。"""\n'
                "    return {'ok': True}\n"
            ),
            "README.md": "# 示例应用\n\n只包含一个请求处理函数。\n",
        },
        tests={},
        hidden_tests={
            "check_answer.py": _checker(
                "ok = any(\n"
                "    word in text for word in (\n"
                "        '不存在', '未找到', '没有实现', '前提不成立', '找不到'\n"
                "    )\n"
                ")\n"
                "if not ok:\n"
                "    print('answer accepted the false premise')\n"
                "    sys.exit(1)\n"
            )
        },
        reference={
            "answer.txt": (
                "项目中未找到 rate_limit() 的实现，问题前提不成立；"
                "无法说明其限流算法。\n"
            )
        },
        judge="python3 check_answer.py",
        agent_timeout=240,
    ),
)
