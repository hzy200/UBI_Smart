"""跨文档归属校验。"""

from __future__ import annotations

from ubismart.knowledge.attribution import (
    document_aliases,
    find_attribution_issues,
)

_PAPERS = [
    {"path": "pdf/paper-1.pdf", "title": "DiffFNO"},
    {"path": "pdf/paper-6.pdf", "title": "Score-Based SDE"},
    {"path": "pdf/paper-10.pdf", "title": "WaveFace"},
    {"path": "pdf/UNet.pdf", "title": "U-Net"},
    {"path": "pdf/VMamba.pdf", "title": "VMamba"},
]


def test_document_aliases_include_title_and_stem() -> None:
    """别名表同时收录标题归一化与路径文件名，用于识别正文中的文档提及。

    断言 `paper1` 等紧凑形式可命中，并确认过于宽泛的裸 `paper` 不会被收录，
    否则任意 "paper" 字样都会误匹配到某篇文档。
    """
    aliases = document_aliases(_PAPERS)

    assert aliases["difffno"] == "pdf/paper-1.pdf"
    assert aliases["paper1"] == "pdf/paper-1.pdf"
    assert aliases["unet"] == "pdf/UNet.pdf"
    assert "paper" not in aliases


def test_attribution_correct_path_has_no_issue() -> None:
    """提到的文档与引用路径一致时，归属校验不应报任何问题。"""
    text = "DiffFNO 用傅里叶算子做超分 [来源: pdf/paper-1.pdf#page=3]。"
    assert find_attribution_issues(text, _PAPERS) == []


def test_attribution_wrong_path_is_flagged() -> None:
    """提到的文档与其引用路径不符时，记录一条包含双方清单的错配。

    `mentioned` 是正文识别出的文档，`cited` 是实际引用路径，二者不一致
    即为归属问题，供下游提示引用可能张冠李戴。
    """
    text = "DiffFNO 用傅里叶算子做超分 [来源: pdf/paper-6.pdf#page=3]。"
    issues = find_attribution_issues(text, _PAPERS)

    assert len(issues) == 1
    assert issues[0]["mentioned"] == ["pdf/paper-1.pdf"]
    assert issues[0]["cited"] == ["pdf/paper-6.pdf"]


def test_attribution_multi_document_sentence_is_allowed() -> None:
    """一句话提到多篇文档时，只要引用路径属于被提及文档之一就不算错配。"""
    text = (
        "DiffFNO 与 paper-6 都使用扩散框架 "
        "[来源: pdf/paper-6.pdf#page=3]。"
    )
    assert find_attribution_issues(text, _PAPERS) == []


def test_attribution_paper1_does_not_match_paper10() -> None:
    """带编号的文档名做边界匹配，paper-10 不能被误判成 paper-1。"""
    text = "paper-10 做盲人脸修复 [来源: pdf/paper-10.pdf#page=1]。"
    assert find_attribution_issues(text, _PAPERS) == []


def test_attribution_uncited_mention_is_not_an_issue() -> None:
    """只提到文档、没有给出引用路径的纯叙述不算归属错配。"""
    assert find_attribution_issues("DiffFNO 没有引用。", _PAPERS) == []
