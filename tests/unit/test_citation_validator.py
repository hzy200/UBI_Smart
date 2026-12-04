"""引用校验：行号范围、空行、note 关键词与大文件降级。"""

from __future__ import annotations

from ubismart.sandbox.fs import SandboxFsTooLarge
from ubismart.workspace.citation import MAX_CITE_BYTES, make_citation_validator


class _Info:
    """`FileStat` 的最小替身：只保留校验用到的字段。"""

    def __init__(self, exists: bool, is_file: bool, size: int) -> None:
        """保存存在性、类型与字节大小。"""
        self.exists = exists
        self.is_file = is_file
        self.size = size


class _Fs:
    """内存文件系统替身：支持 probe/read_text，并可伪造大文件尺寸。"""

    def __init__(
        self,
        files: dict[str, str] | None = None,
        sizes: dict[str, int] | None = None,
    ) -> None:
        """保存文件内容与可选的尺寸覆盖。"""
        self.files = files or {}
        self.sizes = sizes or {}

    def probe(self, path: str) -> tuple[str, _Info]:
        """返回路径与状态；不存在的路径返回 exists=False。"""
        text = self.files.get(path)
        if text is None:
            return path, _Info(False, False, 0)
        size = self.sizes.get(path, len(text.encode("utf-8")))
        return path, _Info(True, True, size)

    def read_text(self, path: str, *, max_bytes: int) -> str:
        """读取文本；超过上限时抛与真实实现一致的异常。"""
        text = self.files[path]
        if len(text.encode("utf-8")) > max_bytes:
            raise SandboxFsTooLarge("文件过大")
        return text


def test_line_zero_is_not_a_verified_citation() -> None:
    """line=0 只表示“未定位”，不能当成已验证的行引用。"""
    validate = make_citation_validator(_Fs({"a.py": "x = 1\n"}))
    assert validate("a.py", 0) is False


def test_line_must_be_within_file() -> None:
    """行号超过文件行数时判否。"""
    validate = make_citation_validator(_Fs({"a.py": "x = 1\ny = 2\n"}))
    assert validate("a.py", 1, "x") is True
    assert validate("a.py", 2, "y") is True
    assert validate("a.py", 3, "x") is False


def test_blank_or_missing_line_is_rejected() -> None:
    """空行与不存在的文件都不能作为证据。"""
    validate = make_citation_validator(_Fs({"a.py": "x = 1\n\n"}))
    assert validate("a.py", 2, "x") is False
    assert validate("missing.py", 1, "x") is False


def test_note_symbol_must_appear_in_file() -> None:
    """note 里的关键符号不在文件中时判否；纯中文 note 只做行校验。"""
    validate = make_citation_validator(
        _Fs({"a.py": "def build_tool():\n    return 1\n"})
    )
    assert validate("a.py", 1, "build_tool 是入口") is True
    assert validate("a.py", 1, "run_server 是入口") is False
    assert validate("a.py", 1, "入口") is True


def test_oversized_file_falls_back_to_non_negative_line() -> None:
    """超大文件不整读，只保留“行号非负”这一层校验。"""
    fs = _Fs({"a.py": "x\n"}, sizes={"a.py": MAX_CITE_BYTES + 1})
    validate = make_citation_validator(fs)
    assert validate("a.py", 1, "anything") is True
    assert validate("a.py", 0, "anything") is False
