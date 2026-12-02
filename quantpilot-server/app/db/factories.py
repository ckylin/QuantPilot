"""根据配置装配 DataFoundry 服务：数据库可用走 SQL，否则回落内存。

判断逻辑统一收在 ``app.db.backend``（含 strict 模式），这里只做装配。
"""

from __future__ import annotations

from app.db.backend import DatabaseBackend, database_available, get_database
from app.db.repositories import (
    ImportBatchRepository,
    MemoryImportBatchRepository,
    MemoryResultArchive,
    ResultArchive,
)

_memory_import_repo: MemoryImportBatchRepository | None = None
_memory_result_archive: MemoryResultArchive | None = None


def has_database() -> bool:
    """配置了数据库且可达。不可达时按 ``QP_DB_STRICT`` 降级或报错。"""
    return database_available()


def _sql_backend() -> DatabaseBackend | None:
    """拿到可用后端并确保表结构就绪。"""
    if not database_available():
        return None
    backend = get_database()
    if backend is None:
        return None
    backend.ensure_schema()
    return backend


def build_data_service():
    """Build DataService backed by SQL when available, memory otherwise."""
    from app.data.catalog import set_catalog
    from app.data.factors import FactorStore, set_factor_store
    from app.data.service import DataService

    backend = _sql_backend()
    if backend is None:
        # 离线/数据库不可达时也要有可用的资产目录，否则因子中心与数据集目录全空。
        from app.data.seed import seed_catalog

        service = DataService()
        seed_catalog(service)
        return service

    from app.db.catalog import SqlAssetCatalog

    catalog = SqlAssetCatalog(backend.session_factory)
    factors = FactorStore(catalog)
    service = DataService(catalog, factors)
    # 全新数据库启动时自动灌入预置资产，否则因子中心/数据集目录全空。
    if not catalog.list():
        from app.data.seed import seed_catalog

        seed_catalog(service)
    # Keep module-level singletons consistent for callers that use them directly.
    set_catalog(catalog)
    set_factor_store(factors)
    return service


def get_import_batch_repository() -> ImportBatchRepository:
    global _memory_import_repo
    backend = _sql_backend()
    if backend is not None:
        from app.db.repositories import SqlImportBatchRepository

        return SqlImportBatchRepository(backend.session_factory)
    if _memory_import_repo is None:
        _memory_import_repo = MemoryImportBatchRepository()
    return _memory_import_repo


def get_result_archive() -> ResultArchive | None:
    """Persistent task/result archive when a database is available."""
    global _memory_result_archive
    backend = _sql_backend()
    if backend is not None:
        from app.db.repositories import SqlResultArchive

        return SqlResultArchive(backend.session_factory)
    if _memory_result_archive is None:
        _memory_result_archive = MemoryResultArchive()
    return _memory_result_archive


def reset_factories() -> None:
    """Test helper: forget in-memory repositories."""
    global _memory_import_repo, _memory_result_archive
    _memory_import_repo = None
    _memory_result_archive = None
