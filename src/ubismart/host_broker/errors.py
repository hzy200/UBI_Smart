"""A2L 业务错误：由 op/policy 抛出，server 统一转成协议响应。"""

from __future__ import annotations


class BrokerOpError(RuntimeError):
    """A2L 业务异常：携带协议错误码，供 server 转成结构化响应。

    与 `HostPathError`、`IsolationError` 等底层异常不同，本异常就是“可以直接
    回给服务端”的终态：`code` 是对外错误码（如 `DENIED_SCOPE`），`message`
    是给人看的说明，`data` 用于附带授权提示等结构化补充信息。

    安全语义：调用方（如 ops）应在授权/路径判定失败时抛出它，让服务端拿到
    明确拒绝原因，而不是把底层异常细节或宿主路径泄漏出去。
    """

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        data: dict | None = None,
    ) -> None:
        """保存错误码、消息与附加数据，供 broker 响应结构化返回。"""
        super().__init__(message or code)
        self.code = code
        self.message = message
        self.data = dict(data or {})
