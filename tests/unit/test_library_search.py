"""词法检索、引用渲染与跨工作区根目录的验收锚点。"""

from __future__ import annotations

from ubismart.library.root import resolve_library_root
from ubismart.library.search import render_hits, score, tokens


class _Settings:
    """只带 `library_root` 的最小配置桩，供根目录解析用例使用。"""

    def __init__(self, root: str) -> None:
        """保存资料库根路径，模拟带 library_root 的配置。"""
        self.library_root = root


class _Sandbox:
    """只提供 home 的沙箱桩：用于验证默认资料库根落在用户主目录下。"""

    def home(self) -> str:
        """返回固定主目录，供默认资料库根解析。"""
        return "/home/tester"


def test_tokens_cover_latin_cjk_and_bigrams() -> None:
    """分词要同时覆盖拉丁词（小写归一）、CJK 单字与二字组，并保留下划线复合词。"""
    result = tokens("HTTPS 接口 API_v2")
    assert "https" in result
    assert "api_v2" in result
    assert "接" in result and "口" in result
    assert "接口" in result


def test_score_prefers_exact_over_partial_and_ignores_empty_query() -> None:
    """全命中得分高于部分命中；空查询与零命中都返回 0，不虚构相关度。"""
    query = tokens("接口 HTTPS")
    exact = score(query, "接口 HTTPS")
    partial = score(query, "接口")
    assert exact > partial > 0
    assert score(set(), "anything") == 0.0
    assert score(query, "无关内容") == 0.0


def test_render_hits_keeps_citations_mode_and_truncates() -> None:
    """渲染检索结果要保留可引用的锚点与检索模式，并对超长文本做截断提示。"""
    hits = [
        {
            "item_id": "lib_a",
            "anchor": "page=3",
            "name": "规范.pdf",
            "heading": "接口",
            "score": 0.75,
            "mode": "hybrid",
            "text": "x" * 2_000,
        }
    ]
    text = render_hits(hits, max_chars=500)
    assert "[lib_a#page=3]" in text
    assert "规范.pdf" in text
    assert "mode=hybrid" in text
    assert "结果已截断" in text


def test_library_root_is_stable_across_workspaces() -> None:
    """显式配置的资料库根跨工作区不变：同一用户不同工作区共享一份资料库。"""
    settings = _Settings("/srv/library/alice")
    sandbox = _Sandbox()
    assert (
        resolve_library_root(settings, sandbox, "/srv/ws/w1")
        == "/srv/library/alice"
    )
    assert (
        resolve_library_root(settings, sandbox, "/srv/ws/w2")
        == "/srv/library/alice"
    )


def test_library_root_default_is_outside_workspace() -> None:
    """未配置时默认根落在工作区之外的主目录，避免资料库被当成项目文件改动。"""
    settings = _Settings("")
    sandbox = _Sandbox()
    root = resolve_library_root(settings, sandbox, "/home/tester/agent-ws")
    assert root == "/home/tester/.agent-library"
    assert not root.startswith("/home/tester/agent-ws")
