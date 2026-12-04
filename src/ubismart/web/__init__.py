"""A2 控制面（Web）包的公开入口。

对外只暴露 `create_app`：调用方（server/control、desktop、测试）通过它构造
一个装配完成的 FastAPI 应用，而不需要了解内部路由、中间件与服务的分层。
"""

from ubismart.web.app import create_app

__all__ = ["create_app"]
