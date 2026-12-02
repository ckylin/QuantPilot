"""数据库层：默认 SQLite，可切 PostgreSQL。

对外只需要两个入口：

    from app.db import get_database, session_scope

- ``get_database()`` → 已配置的后端（引擎 / 会话工厂 / 方言），未启用时返回 None
- ``session_scope()`` → 事务性会话上下文

方言相关的一切（URL 归一化、连接池、PRAGMA、可达性）见 ``app.db.backend``。
"""

from app.db.backend import (
    DatabaseBackend,
    DatabaseConfigError,
    DatabaseDialect,
    DatabaseTarget,
    DatabaseUnavailable,
    build_database,
    database_available,
    get_database,
    reset_database_state,
)
from app.db.catalog import PgAssetCatalog, SqlAssetCatalog
from app.db.repositories import (
    MemoryImportBatchRepository,
    PgAssetRepository,
    PgImportBatchRepository,
    SqlAssetRepository,
    SqlImportBatchRepository,
)
from app.db.schema import SCHEMA_VERSION, SchemaVersionError, ensure_schema, schema_status
from app.db.session import configure_database, get_session_factory, init_db, session_scope

__all__ = [
    "DatabaseBackend",
    "DatabaseConfigError",
    "DatabaseDialect",
    "DatabaseTarget",
    "DatabaseUnavailable",
    "MemoryImportBatchRepository",
    "PgAssetCatalog",
    "PgAssetRepository",
    "PgImportBatchRepository",
    "SCHEMA_VERSION",
    "SchemaVersionError",
    "SqlAssetCatalog",
    "SqlAssetRepository",
    "SqlImportBatchRepository",
    "build_database",
    "configure_database",
    "database_available",
    "ensure_schema",
    "get_database",
    "get_session_factory",
    "init_db",
    "reset_database_state",
    "schema_status",
    "session_scope",
]
