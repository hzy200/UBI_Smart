"""A2L 本地授权：回调、远程桥、stdin 与 Tk 面板的失败/成功路径。"""

from __future__ import annotations

import asyncio
import builtins
import json
import sys
import types
from typing import Any

from ubismart.host_broker.consent import (
    AutoConsent,
    CallbackConsent,
    RemoteConsent,
    StdinConsent,
    TkConsent,
    _ttl_text,
    _verb_text,
)
from ubismart.host_broker.protocol import Frame


def _frame(**payload: Any) -> Frame:
    """构造一个授权请求帧。"""
    return Frame(type="grant.request", payload=dict(payload))


def test_auto_and_callback_consent() -> None:
    """AutoConsent 按传入布尔值放行；CallbackConsent 支持同步与异步回调。"""
    assert asyncio.run(AutoConsent(True).ask(_frame())) is True
    assert asyncio.run(AutoConsent(False).ask(_frame())) is False

    seen: list[Frame] = []

    def sync(request: Frame) -> bool:
        """记录请求并返回允许。"""
        seen.append(request)
        return True

    assert asyncio.run(CallbackConsent(sync).ask(_frame())) is True
    assert seen

    async def async_cb(_request: Frame) -> bool:
        """异步回调直接返回拒绝。"""
        return False

    assert asyncio.run(CallbackConsent(async_cb).ask(_frame())) is False


def test_consent_text_helpers() -> None:
    """TTL 与动词的人读文本：0 表示仅本次，按小时/分钟/秒择优，未知动词原样显示。"""
    assert _ttl_text(0) == "仅本次请求"
    assert _ttl_text(7200) == "2 小时"
    assert _ttl_text(300) == "5 分钟"
    assert _ttl_text(17) == "17 秒"
    assert _verb_text(["read", "exec"]) == "读取文件、执行命令"
    assert _verb_text(["custom"]) == "custom"
    assert _verb_text([]) == "（未说明）"


class _Widget:
    """Tk 控件的假实现：记录构造参数与是否被销毁，吞掉无意义的方法调用。"""

    created: list[_Widget] = []

    def __init__(self, *args, **kwargs) -> None:
        """记录构造参数并登记实例。"""
        self.kwargs = dict(kwargs)
        self.destroyed = False
        _Widget.created.append(self)

    def pack(self, *args, **kwargs) -> None:
        """空实现，模拟布局调用。"""
        pass

    def configure(self, *args, **kwargs) -> None:
        """合并记录配置项。"""
        self.kwargs.update(kwargs)

    def title(self, *args) -> None:
        """空实现，模拟设置标题。"""
        pass

    def resizable(self, *args) -> None:
        """空实现，模拟窗口缩放设置。"""
        pass

    def attributes(self, *args) -> None:
        """空实现，模拟窗口属性设置。"""
        pass

    def protocol(self, *args) -> None:
        """空实现，模拟关闭协议绑定。"""
        pass

    def bind(self, *args) -> None:
        """空实现，模拟事件绑定。"""
        pass

    def update_idletasks(self) -> None:
        """空实现，模拟刷新布局。"""
        pass

    def winfo_reqheight(self) -> int:
        """返回固定请求高度。"""
        return 300

    def winfo_screenwidth(self) -> int:
        """返回固定屏幕宽度。"""
        return 1920

    def winfo_screenheight(self) -> int:
        """返回固定屏幕高度。"""
        return 1080

    def geometry(self, *args) -> None:
        """空实现，模拟窗口几何设置。"""
        pass

    def lift(self) -> None:
        """空实现，模拟置顶。"""
        pass

    def focus_force(self) -> None:
        """空实现，模拟强制聚焦。"""
        pass

    def focus_set(self) -> None:
        """空实现，模拟聚焦。"""
        pass

    def mainloop(self) -> None:
        """空实现，模拟进入事件循环。"""
        pass

    def destroy(self) -> None:
        """标记控件已销毁。"""
        self.destroyed = True


class _Root(_Widget):
    """Tk 根窗口的假实现。"""


class _Var:
    """布尔变量的假实现。"""

    def __init__(self, value: bool = False) -> None:
        """保存初始布尔值。"""
        self.value = bool(value)

    def get(self) -> bool:
        """返回当前值。"""
        return self.value

    def set(self, value: bool) -> None:
        """更新当前值。"""
        self.value = bool(value)


def _fake_tk(monkeypatch) -> None:
    """把 tkinter 换成假的模块，避免真的开窗口。"""
    _Widget.created = []
    tk = types.ModuleType("tkinter")
    tk.Frame = _Widget
    tk.Label = _Widget
    tk.Button = _Widget
    tk.Checkbutton = _Widget
    tk.BooleanVar = _Var
    tk.Tk = _Root
    font = types.ModuleType("tkinter.font")
    font.Font = lambda *args, **kwargs: object()
    tk.font = font
    monkeypatch.setitem(sys.modules, "tkinter", tk)
    monkeypatch.setitem(sys.modules, "tkinter.font", font)


def _buttons() -> list[_Widget]:
    """取出创建过的按钮类控件（带 text 参数的那些）。"""
    return [w for w in _Widget.created if "text" in w.kwargs]


def test_tk_build_allow_and_deny(monkeypatch) -> None:
    """Tk 面板的「允许/拒绝」按钮分别把结果置为 True/False。"""
    _fake_tk(monkeypatch)
    result = {"allow": False}
    consent = TkConsent()
    consent._build(
        sys.modules["tkinter"],
        sys.modules["tkinter.font"],
        _Root(),
        result,
        scope=["/tmp/a"],
        verbs=["read"],
        ttl_s=60,
        reason="",
        sensitive=False,
    )
    allow = next(w for w in _buttons() if w.kwargs["text"] == "允许本次")
    deny = next(w for w in _buttons() if w.kwargs["text"] == "拒绝")
    allow.kwargs["command"]()
    assert result["allow"] is True

    result["allow"] = False
    deny.kwargs["command"]()
    assert result["allow"] is False


def test_tk_build_sensitive_requires_checkbox(monkeypatch) -> None:
    """敏感根需要先勾选确认框，否则点「允许」也不会放行。"""
    _fake_tk(monkeypatch)
    result = {"allow": False}
    TkConsent()._build(
        sys.modules["tkinter"],
        sys.modules["tkinter.font"],
        _Root(),
        result,
        scope=[f"/p/{i}" for i in range(8)],
        verbs=["write", "exec"],
        ttl_s=7200,
        reason="同步项目",
        sensitive=True,
    )
    check = next(
        w for w in _Widget.created if "variable" in w.kwargs
    )
    allow = next(w for w in _buttons() if w.kwargs["text"] == "允许本次")
    allow.kwargs["command"]()
    assert result["allow"] is False

    check.kwargs["variable"].set(True)
    check.kwargs["command"]()
    allow.kwargs["command"]()
    assert result["allow"] is True


def test_tk_ask_sync_paths(monkeypatch) -> None:
    """tkinter 不可用（或导入失败）时同步审批 fail-closed 为 False。"""
    _fake_tk(monkeypatch)
    assert (
        TkConsent()._ask_sync(
            _frame(scope=["/tmp"], verbs=["read"], ttl_s=0)
        )
        is False
    )

    monkeypatch.setitem(sys.modules, "tkinter", None)
    assert TkConsent()._ask_sync(_frame()) is False


class _Response:
    """urllib 响应的假实现：read 返回预置 JSON。"""

    def __init__(self, payload: Any) -> None:
        """保存待返回的 JSON 载荷。"""
        self.payload = payload

    def read(self) -> bytes:
        """把载荷序列化为 UTF-8 字节。"""
        return json.dumps(self.payload).encode()

    def __enter__(self):
        """返回自身供 with 使用。"""
        return self

    def __exit__(self, *args) -> bool:
        """不吞异常，正常退出上下文。"""
        return False


class _Opener:
    """按顺序返回预置响应的假 opener，可注入异常模拟桥接失败。"""

    def __init__(self, responses: list[Any]) -> None:
        """保存响应队列并初始化调用计数。"""
        self.responses = list(responses)
        self.calls = 0

    def open(self, request, timeout=10):
        """依次返回预置响应，遇到异常则抛出。"""
        self.calls += 1
        item = self.responses.pop(0) if self.responses else {"state": "pending"}
        if isinstance(item, Exception):
            raise item
        return _Response(item)


def _remote(responses: list[Any], **kwargs) -> RemoteConsent:
    """构造用假 opener 驱动的远程审批客户端。"""
    consent = RemoteConsent("http://127.0.0.1:9", "tok", **kwargs)
    consent._opener = _Opener(responses)
    return consent


def test_remote_consent_states() -> None:
    """远程审批各状态：允许/拒绝/缺失/桥接失败/轮询偶发失败恢复/超时。"""
    request = _frame(scope=["/tmp"], verbs=["read"], ttl_s=60)
    assert _remote([{"id": "c1"}, {"state": "allowed"}])._ask_sync(
        request
    ) is True
    assert _remote([{"id": "c1"}, {"state": "denied"}])._ask_sync(
        request
    ) is False
    assert _remote([{"id": "c1"}, {"state": "missing"}])._ask_sync(
        request
    ) is False
    assert _remote([{"id": ""}])._ask_sync(request) is False
    assert _remote([RuntimeError("bridge down")])._ask_sync(request) is False
    # 轮询偶发失败后恢复。
    assert _remote(
        [{"id": "c1"}, RuntimeError("poll"), {"state": "allowed"}]
    )._ask_sync(request) is True
    # 超时。
    assert _remote(
        [{"id": "c1"}], poll_s=0.1, timeout_s=0.01
    )._ask_sync(request) is False


def test_stdin_consent(monkeypatch) -> None:
    """stdin 审批：输入 y 放行、n 拒绝。"""
    monkeypatch.setattr(builtins, "input", lambda _prompt: "y")
    assert asyncio.run(
        StdinConsent().ask(_frame(scope=["/tmp"], verbs=["read"]))
    ) is True
    monkeypatch.setattr(builtins, "input", lambda _prompt: "n")
    assert asyncio.run(StdinConsent().ask(_frame(sensitive=True))) is False


def test_tk_import_failure(monkeypatch) -> None:
    """tkinter 无法导入时审批 fail-closed 为 False。"""
    monkeypatch.setitem(sys.modules, "tkinter", None)
    assert TkConsent()._ask_sync(_frame()) is False
