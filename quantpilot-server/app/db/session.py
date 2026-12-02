"""Engine / session 便捷入口（兼容门面）。

真正的后端抽象在 ``app.db.backend``：方言识别、URL 归一化、连接池、SQLite
PRAGMA、可达性探测都在那里。这里保留历史函数名，避免调用方与测试大改；
新代码请直接使用 ``get_database()``。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.db.backend import (
    DatabaseBackend,
    DatabaseConfigError,
    DatabaseTarget,
    build_database,
    create_engine_for,
    database_available,  # noqa: F401 - 兼容旧导入路径
    get_database,
    reset_database_state,
    set_database,
)

__all__ = [
    "configure_database",
    "database_available",
    "get_database",
    "get_engine",
    "get_session_factory",
    "init_db",
    "make_engine",
    "reset_database",
    "session_scope",
]


def make_engine(url: str, echo: bool = False) -> Engine:
    """按 URL 建引擎（不安装为全局单例）。"""
    target = DatabaseTarget.parse(url)
    if target is None:
        raise DatabaseConfigError("该 URL 表示关闭数据库，无法创建引擎。")
    return create_engine_for(target, echo=echo)


def configure_database(url: str | None = None, echo: bool | None = None) -> Engine | None:
    """(重新)配置全局后端。``url`` 省略时取 ``settings.database_url``。

    返回引擎；返回 ``None`` 表示当前配置不使用 SQL 存储。
    """
    resolved = settings.database_url if url is None else url
    backend = build_database(resolved, echo=settings.db_echo if echo is None else echo)
    set_database(backend)
    return backend.engine if backend is not None else None


def get_engine() -> Engine:
    backend = get_database()
    if backend is None:
        raise RuntimeError(
            "当前配置未启用数据库（QP_DATABASE_URL=none）。"
            "请设置 QP_DATABASE_URL，或在测试中调用 configure_database('sqlite://')。"
        )
    return backend.engine


def get_session_factory() -> sessionmaker[Session]:
    backend = get_database()
    if backend is None:
        raise RuntimeError(
            "当前配置未启用数据库（QP_DATABASE_URL=none）。"
            "请设置 QP_DATABASE_URL，或在测试中调用 configure_database('sqlite://')。"
        )
    return backend.session_factory


@contextmanager
def session_scope() -> Iterator[Session]:
    backend: DatabaseBackend | None = get_database()
    if backend is None:
        raise RuntimeError("当前配置未启用数据库，无法开启会话。")
    with backend.session() as session:
        yield session


def init_db(engine: Engine | None = None) -> None:
    """建表并校验 schema 版本（幂等）。"""
    if engine is not None:
        from app.db.schema import ensure_schema

        ensure_schema(engine)
        return
    backend = get_database()
    if backend is None:
        raise RuntimeError("当前配置未启用数据库，无法初始化 schema。")
    backend.ensure_schema()


def reset_database() -> None:
    """测试辅助：释放引擎、清空单例与可达性缓存。"""
    reset_database_state()
