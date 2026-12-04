"""终端控制序列清洗：只保留 SGR 颜色，删除 OSC/CSI 操作。"""

from __future__ import annotations

from ubismart.protocol.terminal_text import sanitize_terminal_text


def test_plain_text_is_unchanged() -> None:
    """普通文本原样返回；非字符串输入转成字符串，None 视为空串。"""
    assert sanitize_terminal_text("hello\nworld") == "hello\nworld"
    assert sanitize_terminal_text(None) == ""
    assert sanitize_terminal_text(123) == "123"


def test_sgr_color_is_kept() -> None:
    """SGR（颜色/样式）是唯一保留的控制序列，truecolor 形式也一样。"""
    text = "\x1b[31mred\x1b[0m"
    assert sanitize_terminal_text(text) == text
    assert (
        sanitize_terminal_text("\x1b[38;5;196mred\x1b[0m")
        == "\x1b[38;5;196mred\x1b[0m"
    )


def test_cursor_and_screen_control_are_removed() -> None:
    """清屏、移动光标、隐藏光标等非 SGR 序列一律删除，只留下可见文本。"""
    assert sanitize_terminal_text("\x1b[2J\x1b[Hhome") == "home"
    assert sanitize_terminal_text("\x1b[?25lhide\x1b[?25h") == "hide"
    assert sanitize_terminal_text("\x1b[1Aup") == "up"


def test_osc_and_dcs_payloads_are_removed() -> None:
    """OSC/DCS 整段（含载荷与终止符）都要删掉，防止剪贴板注入等操作。"""
    # OSC 52 剪贴板注入
    assert (
        sanitize_terminal_text("a\x1b]52;c;cm0gLXJm\x07b") == "ab"
    )
    # OSC 标题，以 ST 结束
    assert sanitize_terminal_text("\x1b]0;title\x1b\\ok") == "ok"
    # DCS 查询
    assert sanitize_terminal_text("\x1bP1;2qpayload\x1b\\x") == "x"


def test_c0_controls_are_removed_but_newline_kept() -> None:
    """C0 控制字符被剔除，但制表符与换行保留，以维持可读排版。"""
    assert sanitize_terminal_text("a\x00b\x08c\td\ne\rf") == "abc\td\nef"
    assert sanitize_terminal_text("tail\x1b") == "tail"
