"""A2 控制面（Phase B）。

边界：只管理业务数据与路由，不执行工具、不直接读写工作区。
账号、会话、审批、PAT、用量/配额索引等业务数据由本包落 MySQL（SQLite 仅
本地开发/测试）；工作区文件、checkpoint 与审计原文不归 A2。

安全语境（详见 `docs/THREAT_MODEL.md` T3）：多用户公网部署下，本包负责认证、
租户隔离与四眼审批等控制；前端与服务端均不得凭 A2 直接产生执行副作用。
Standalone 不导入本包；只有配置了 A2 数据源或显式使用控制面时才加载。
"""

from ubismart.control.store import ControlStore

__all__ = ["ControlStore"]
