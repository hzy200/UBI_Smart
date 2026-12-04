"""指令分块与任务相关检索：按标题层级切块，并在预算内保留根/安全/相关章节。"""

from __future__ import annotations

from ubismart.identity.instructions import (
    parse_instruction_chunks,
    select_instruction_text,
)


def test_parse_chunks_tracks_heading_hierarchy() -> None:
    """每个分块的 heading 记录从根到自身的完整层级路径，便于按上下文检索。"""
    text = "# Root\nintro\n## Safety\n禁止 rm -rf\n## Build\npytest\n"

    chunks = parse_instruction_chunks(text, "AGENTS.md")

    assert [chunk.heading for chunk in chunks] == [
        "Root",
        "Root > Safety",
        "Root > Build",
    ]


def test_select_keeps_root_safety_and_relevant_sections() -> None:
    """裁剪时始终保留根与安全章节，再按 query/路径/步骤类型挑选相关章节。"""
    full = "\n".join(
        [
            "### AGENTS.md",
            "# Root",
            "## 安全规则",
            "所有写操作必须审批，禁止读取 .env。",
            "## 实现规则",
            "修改代码前先 file_read，然后 file_edit。",
            "## 无关章节",
            "这里讲部署监控。" + "x" * 200,
            "### src/graph/AGENTS.md",
            "## 图节点",
            "plan 节点负责规划。",
        ]
    )

    selected = select_instruction_text(
        full,
        paths=["src/graph/act.py"],
        step_kind="implement",
        query="修改 act 节点",
        max_chars=200,
    )

    assert "安全规则" in selected
    assert "实现规则" in selected
    assert "无关章节" not in selected
    assert "图节点" in selected


def test_select_returns_small_text_unchanged() -> None:
    """未超预算时原样返回，不做分块或重排。"""
    full = "### AGENTS.md\n# Root\n短规则"
    assert select_instruction_text(full, max_chars=10_000) == full
