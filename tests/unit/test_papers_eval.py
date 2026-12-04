"""论文联合评测样本与判定的离线自检（不依赖固定三篇）。

用例数量随 `pdf/` 里的论文篇数伸缩，这里用假的 WorkerResult 覆盖样本构造、
判定通过/失败路径（覆盖、引用、证据矩阵、归属）与报告/创新两类特殊判定，
全部不需要真实 PDF、WSL 或模型。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))

from papers import (  # noqa: E402
    PDF_DIR,
    REPORT_SECTIONS,
    build_cases,
    case_inputs,
    discover_papers,
    evaluate_innovation_case,
    evaluate_report_case,
    evaluate_result,
)

from ubismart.orchestrator.contracts import WorkerResult  # noqa: E402


def _paper(paper_id: str, index: int) -> dict[str, object]:
    """构造一篇最小的论文元数据（前 3 篇的 id 视为已知论文）。"""
    return {
        "id": paper_id,
        "source": f"/tmp/paper-{index}.pdf",
        "workspace": f"Paper{index}.pdf",
        "title": paper_id,
        "pages": 1,
        "known": paper_id in {"unet", "vmamba", "dps"},
    }


def _literal(pattern: str) -> str:
    """把正则式的概念模式还原成可出现在答案里的字面量。"""
    return pattern.replace("\\", "")


def _fake_result(case, *, drop_doc: str = "") -> WorkerResult:
    """构造一份「看似满足要求」的假结果：答案含概念与引用、矩阵与覆盖齐全。

    `drop_doc` 用来故意漏掉某篇文档的引用与来源，测试未引用检测。
    """
    inputs = [path for path in case_inputs(case) if path != drop_doc]
    answer = " ".join(
        _literal(pattern)
        for group in case.get("concepts") or []
        for pattern in group["any"][: int(group.get("min_hits", 1))]
    )
    answer += " " + " ".join(f"[来源: {path}#page=1]" for path in inputs)
    sources = [
        {
            "path": path,
            "anchor": "page=1",
            "quote": "证据原文",
            "claim": "结论",
            "quote_verified": True,
            "quote_span": {"start": 0, "end": 4, "page": 1},
        }
        for path in inputs
        for _ in range(3)
    ]
    matrix = [
        {
            "path": path,
            "title": Path(str(path)).stem,
            "problem": "问题",
            "method": "方法",
            "algorithm": "算法",
            "experiments": "实验",
            "limitations": "局限",
            "innovations": "创新",
            "conclusion": "结论",
            "evidence": [],
        }
        for path in case_inputs(case)
    ]
    return WorkerResult(
        task_id=case["id"],
        role="document",
        status="success",
        summary=answer,
        sources=sources,
        matrix=matrix,
        attribution_issues=[],
        coverage={
            "status": "complete",
            "documents": [
                {
                    "path": path,
                    "pages": 1,
                    "read_ranges": ["1"],
                    "unread": [],
                    "status": "complete",
                }
                for path in case_inputs(case)
            ],
        },
        input_tokens=10,
        output_tokens=5,
        duration_ms=100,
    )


def test_cases_scale_with_paper_count() -> None:
    """用例数量与输入文档数无关固定值：每篇论文都进入 case_inputs，各类门槛有值。"""
    two = [_paper("unet", 1), _paper("vmamba", 2)]
    five = [
        _paper("unet", 1),
        _paper("vmamba", 2),
        _paper("dps", 3),
        _paper("paper4", 4),
        _paper("paper5", 5),
    ]
    for papers in (two, five):
        cases = build_cases(papers)
        ids = {case["id"] for case in cases}
        assert "papers/cross_method" in ids
        assert "papers/cross_limits" in ids
        for case in cases:
            assert case["papers"] == papers
            assert len(case_inputs(case)) == len(papers)
            if case.get("kind") == "report":
                assert case["required_sections"]
                assert case["min_report_chars"] > 0
            elif case.get("kind") == "innovation":
                assert case["min_candidates"] > 0
                assert case["min_supported"] > 0
            else:
                assert case["max_answer_chars"] > 0
            for group in case.get("concepts") or []:
                assert group["any"]
                assert int(group.get("min_hits", 1)) >= 1


def test_cases_without_known_papers_skip_number_case() -> None:
    """没有已知论文时不生成跨文档数值检索用例，方法对比只剩 comparison 组。"""
    papers = [_paper("paper1", 1), _paper("paper2", 2)]
    cases = build_cases(papers)
    ids = {case["id"] for case in cases}

    assert ids == {
        "papers/cross_method",
        "papers/cross_limits",
        "papers/innovation",
        "papers/report",
    }
    method = next(case for case in cases if case["id"] == "papers/cross_method")
    assert [group["name"] for group in method["concepts"]] == ["comparison"]


def test_evaluate_result_passes_for_different_document_counts() -> None:
    """2 篇与 4 篇时，构造良好的结果都能通过，且引用覆盖全部必需文档。"""
    for papers in (
        [_paper("unet", 1), _paper("vmamba", 2)],
        [
            _paper("unet", 1),
            _paper("vmamba", 2),
            _paper("dps", 3),
            _paper("paper4", 4),
        ],
    ):
        for case in build_cases(papers):
            if case.get("kind") in {"report", "innovation"}:
                continue
            report = evaluate_result(_fake_result(case), case)
            assert report["passed"], report["reasons"]
            assert report["coverage_complete"] is True
            assert len(report["cited_expected_docs"]) == len(
                report["required_docs"]
            )
            assert report["judgement"]["supported"] is True


def _report_text(case) -> str:
    """拼一份含全部必需章节与来源引用的报告文本。"""
    body = "\n\n".join(
        f"## {name}\n" + "内容。" * 80 for name in REPORT_SECTIONS
    )
    refs = " ".join(
        f"[来源: {path}#page=1]"
        for path in case.get("required_cited_docs") or []
    )
    return body + "\n\n" + refs


def _author_result() -> WorkerResult:
    """构造一份写作角色成功产出报告文件的结果。"""
    return WorkerResult(
        task_id="author",
        role="author",
        status="success",
        summary="已生成报告",
        output_path="reports/paper-report.md",
        files=["reports/paper-report.md"],
        input_tokens=10,
        output_tokens=5,
        duration_ms=10,
    )


def _review_result(*, ok: bool = True) -> WorkerResult:
    """构造审查角色的结果：ok=True 通过，否则给出「缺少必需章节」的发现。"""
    return WorkerResult(
        task_id="review",
        role="review",
        status="success" if ok else "partial",
        findings=[
            "reports/paper-report.md 校验通过"
            if ok
            else "reports/paper-report.md: 缺少必需章节：创新"
        ],
    )


def test_innovation_case_and_evaluation() -> None:
    """创新用例把候选数、受支持候选数与证据文档数纳入判定。"""
    papers = [_paper("unet", 1), _paper("vmamba", 2), _paper("dps", 3)]
    case = next(
        item for item in build_cases(papers)
        if item["id"] == "papers/innovation"
    )
    inputs = case_inputs(case)
    candidates = [
        {
            "title": f"候选 {index}",
            "gap": "空白",
            "insight": "洞见",
            "hypothesis": "假设",
            "novelty_claim": "新意",
            "prior_art_contrast": "差异",
            "falsifiable_experiment": "实验",
            "risks": "风险",
            "confidence": "medium",
            "supported": index == 0,
            "evidence_docs": [inputs[index % 2]],
            "evidence": [
                {
                    "path": inputs[index % 2],
                    "anchor": "page=1",
                    "claim": "证据",
                    "quote": "原文",
                }
            ],
        }
        for index in range(3)
    ]
    innovation = {
        "candidates": candidates,
        "issues": [],
        "input_tokens": 10,
        "output_tokens": 5,
    }

    report = evaluate_innovation_case(
        case, _fake_result(case), innovation
    )

    assert report["passed"], report["reasons"]
    assert report["candidates"] == 3
    assert report["supported_candidates"] == 1
    assert len(report["evidence_docs"]) >= case["min_evidence_docs"]


def test_report_case_and_evaluation() -> None:
    """报告用例要求必需章节齐全、审查通过且覆盖全部文档。"""
    papers = [_paper("unet", 1), _paper("vmamba", 2), _paper("dps", 3)]
    case = next(
        item for item in build_cases(papers)
        if item["id"] == "papers/report"
    )
    assert case["kind"] == "report"
    assert case["required_sections"] == REPORT_SECTIONS

    report = evaluate_report_case(
        case,
        _fake_result(case),
        _author_result(),
        _review_result(),
        _report_text(case),
    )

    assert report["passed"], report["reasons"]
    assert all(report["sections"].values())
    assert len(report["cited_expected_docs"]) == len(case["papers"])


def test_report_case_flags_missing_section_and_failed_check() -> None:
    """缺章节与审查未通过要分别出现在失败原因里。"""
    papers = [_paper("unet", 1), _paper("vmamba", 2)]
    case = next(
        item for item in build_cases(papers)
        if item["id"] == "papers/report"
    )
    text = _report_text(case).replace("## 创新", "")
    report = evaluate_report_case(
        case, _fake_result(case), _author_result(), _review_result(ok=False), text
    )

    assert report["passed"] is False
    assert any("缺少章节" in reason for reason in report["reasons"])
    assert any("report_check 未通过" in reason for reason in report["reasons"])


def test_number_case_requires_only_asked_known_docs() -> None:
    """数值用例只要求引用被问到的已知论文，多出来的文档不算必需。"""
    papers = [
        _paper("unet", 1),
        _paper("vmamba", 2),
        _paper("dps", 3),
        _paper("paper4", 4),
    ]
    case = next(
        item for item in build_cases(papers)
        if item["id"] == "papers/cross_numbers"
    )
    extra = case_inputs(case)[3]
    assert extra not in case["required_cited_docs"]

    result = _fake_result(case)
    result.summary = result.summary.replace(f"[来源: {extra}#page=1]", "")
    result.sources = [
        source for source in result.sources if source["path"] != extra
    ]
    report = evaluate_result(result, case)

    assert report["passed"], report["reasons"]
    assert extra not in report["cited_expected_docs"]


def test_evaluate_result_allows_covered_page_without_extracted_point() -> None:
    """页面在读覆盖内但未抽到点，只记为引用告警、可降级通过、不算判定失败。"""
    papers = [_paper("unet", 1), _paper("vmamba", 2)]
    case = build_cases(papers)[0]
    result = _fake_result(case)
    target = case_inputs(case)[0]
    result.sources = [
        source for source in result.sources if source["path"] != target
    ] + [{"path": target, "anchor": "page=2", "quote": "q", "claim": "c"}] * 3
    result.summary = result.summary.replace(
        f"[来源: {target}#page=1]", f"[来源: {target}#page=7]"
    )
    for document in result.coverage["documents"]:
        document["pages"] = 10
        document["read_ranges"] = ["1-10"]

    report = evaluate_result(result, case)

    assert report["passed"], report["reasons"]
    assert report["citation_warnings"] == [f"{target}#page=7"]
    assert report["judgement"]["supported"] is False


def test_evaluate_result_rejects_page_outside_coverage() -> None:
    """引用页码超出已读覆盖范围时判定失败（不能假装读过没读的页）。"""
    papers = [_paper("unet", 1), _paper("vmamba", 2)]
    case = build_cases(papers)[0]
    result = _fake_result(case)
    target = case_inputs(case)[0]
    result.sources = [
        source for source in result.sources if source["path"] != target
    ] + [{"path": target, "anchor": "page=2", "quote": "q", "claim": "c"}] * 3
    result.summary = result.summary.replace(
        f"[来源: {target}#page=1]", f"[来源: {target}#page=99]"
    )
    for document in result.coverage["documents"]:
        document["pages"] = 10
        document["read_ranges"] = ["1-10"]

    report = evaluate_result(result, case)

    assert report["passed"] is False
    assert any("judge 未通过" in reason for reason in report["reasons"])
    assert report["citation_warnings"] == []


def test_evaluate_result_flags_attribution_issue() -> None:
    """归属错配（提到的文档与引用路径不一致）记为失败原因。"""
    papers = [_paper("unet", 1), _paper("vmamba", 2)]
    case = build_cases(papers)[0]
    result = _fake_result(case)
    result.attribution_issues = [
        {
            "mentioned": ["pdf/Paper1.pdf"],
            "cited": ["pdf/Paper2.pdf"],
            "text": "错配",
        }
    ]
    report = evaluate_result(result, case)

    assert report["passed"] is False
    assert any("归属错配" in reason for reason in report["reasons"])


def test_evaluate_result_flags_sparse_matrix() -> None:
    """证据矩阵槽位不足时判定失败。"""
    papers = [_paper("unet", 1), _paper("vmamba", 2)]
    case = build_cases(papers)[0]
    result = _fake_result(case)
    result.matrix = []
    report = evaluate_result(result, case)

    assert report["passed"] is False
    assert any("证据矩阵槽位不足" in reason for reason in report["reasons"])


def test_evaluate_result_flags_missing_document_citation() -> None:
    """答案漏引某篇必需文档时，失败原因里点名该文档。"""
    papers = [_paper("unet", 1), _paper("vmamba", 2), _paper("dps", 3)]
    case = build_cases(papers)[0]
    missing = case_inputs(case)[-1]
    report = evaluate_result(_fake_result(case, drop_doc=missing), case)

    assert report["passed"] is False
    assert any("未引用要求的文档" in reason for reason in report["reasons"])
    assert any(missing in reason for reason in report["reasons"])


def test_evaluate_result_flags_missing_concepts() -> None:
    """答案缺少要求的概念要点时判定失败。"""
    papers = [_paper("unet", 1), _paper("vmamba", 2)]
    case = build_cases(papers)[0]
    result = _fake_result(case)
    result.summary = " ".join(
        f"[来源: {path}#page=1]" for path in case_inputs(case)
    )
    report = evaluate_result(result, case)

    assert report["passed"] is False
    assert any("缺少概念" in reason for reason in report["reasons"])


def test_discover_papers_recognizes_known_and_unknown_files(tmp_path) -> None:
    """只认 .pdf；已知文件名映射固定 id，未知文件给 paperN 并规范化 workspace。"""
    (tmp_path / "A.pdf").write_bytes(b"")
    (tmp_path / "U-Net.pdf").write_bytes(b"")
    (tmp_path / "ignore.txt").write_text("x", encoding="utf-8")

    papers = discover_papers(tmp_path)

    assert [paper["title"] for paper in papers] == ["A", "U-Net"]
    assert [paper["id"] for paper in papers] == ["paper1", "unet"]
    assert papers[1]["workspace"] == "UNet.pdf"


def test_paper_sources_exist_when_pdf_folder_is_present() -> None:
    """有 pdf/ 语料时，扫描出的每篇论文源文件都真实存在；无语料则跳过。"""
    papers = discover_papers(PDF_DIR)
    if not papers:
        pytest.skip("未提供 pdf/ 语料目录")
    for paper in papers:
        assert Path(str(paper["source"])).is_file()
