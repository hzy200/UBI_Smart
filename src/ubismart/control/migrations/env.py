"""Alembic 环境：URL 优先取配置，其次取 AGENT_CONTROL_DB_URL。"""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, pool

from ubismart.control.schema import Base

config = context.config
# 迁移所需的表定义与 ORM 共用同一份元数据，避免两边漂移。
target_metadata = Base.metadata


def _url() -> str:
    """解析迁移连接串：优先 Alembic 配置，回退到运行时 control_db_url。"""
    url = str(config.get_main_option("sqlalchemy.url") or "").strip()
    if url:
        return url
    from ubismart.config import get_settings

    url = str(get_settings().control_db_url or "").strip()
    if not url:
        raise RuntimeError("AGENT_CONTROL_DB_URL 未配置")
    return url


def run_migrations_offline() -> None:
    """离线模式：不建立连接，只按 URL 方言渲染 SQL 脚本。"""
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """在线模式：建短连接执行迁移；NullPool 保证用完即释放。"""
    engine = create_engine(_url(), poolclass=pool.NullPool, future=True)
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
