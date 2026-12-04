"""文档一致性规则的单测。

`check_docs.py` 第 9 项防止活文档手抄「N 个领域事件」再次漂移：
ARCHITECTURE 曾写 28，而生成的契约已有 34 个。同时锁定生成契约不参与
文档体量软警告（它随配置项增长，不该由人去拆分）。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "check_docs", ROOT / "scripts" / "check_docs.py"
)
assert _SPEC is not None and _SPEC.loader is not None
check_docs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_docs)

# 当前生成契约里的领域事件数；活文档手抄的数字必须与它一致。
COUNT = 34


def test_stale_count_is_rejected_even_when_wrapped() -> None:
    """过时的「28 个领域事件」即使被换行拆开也要报错，并指出位置与正确数字。"""
    text = "事件唯一契约仍是 `events.py`（28 个领域\n事件）。"
    errors = check_docs.event_claim_errors(text, "docs/ARCHITECTURE.md", COUNT)
    assert len(errors) == 1
    assert "28" in errors[0] and "34" in errors[0]
    assert "docs/ARCHITECTURE.md:1" in errors[0]


def test_pointer_instead_of_number_is_preferred() -> None:
    """用指针引用契约而不是手抄数量时，规则不应误报。"""
    text = "事件清单以 contracts/events.md 为准，不要手抄数量。"
    assert check_docs.event_claim_errors(text, "docs/ARCHITECTURE.md", COUNT) == []


def test_matching_count_is_accepted() -> None:
    """手抄数字恰好等于当前值时不应报错。"""
    assert check_docs.event_claim_errors("共 34 个领域事件类型。", "README.md", COUNT) == []


def test_generated_and_archive_documents_are_exempt() -> None:
    """生成契约与归档阶段文档豁免该规则，只有活文档需要被检查。"""
    assert check_docs.is_event_claim_exempt("docs/contracts/events.md")
    assert check_docs.is_event_claim_exempt("docs/archive/phases/PHASE_A.md")
    assert not check_docs.is_event_claim_exempt("docs/ARCHITECTURE.md")


def test_current_repository_has_no_stale_event_claims() -> None:
    """对当前仓库全量扫描：事件数量必须与生成契约一致，不允许漂移。"""
    errors, count = check_docs.check_event_claims(check_docs.collect_doc_files())
    assert count > 0
    assert errors == []


def test_generated_contracts_are_exempt_from_doc_soft_limit() -> None:
    """生成契约随配置项增长，不应触发文档体量软警告，也不该逼人去拆分。"""
    path = check_docs.DOCS / "contracts" / "config.md"
    hard, soft = check_docs.check_budgets([path])
    assert hard == [] and soft == []
