"""数据库后端抽象层的单元测试。

只测"配置 → 目标 → 引擎 → 会话 → schema"这条装配链，不连真实 PostgreSQL；
PG 相关用例只校验参数与 URL 处理，避免测试依赖外部服务。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.pool import StaticPool

from app.core.config import PROJECT_ROOT, Settings, settings
from app.db.backend import (
    DatabaseConfigError,
    DatabaseTarget,
    DatabaseUnavailable,
    build_database,
    database_available,
    engine_options,
    reset_database_state,
)
from app.db.models import AssetRow
from app.db.schema import SCHEMA_VERSION, SchemaVersionError, ensure_schema
from app.db.session import configure_database, init_db, reset_database, session_scope


def test_default_config_is_sqlite() -> None:
    default = Settings.model_fields["database_url"].default
    assert default.startswith("sqlite:///")
    target = DatabaseTarget.parse(default)
    assert target is not None and target.is_sqlite and target.persistent


@pytest.mark.parametrize("raw", ["", "   ", "none", "NONE", "memory", "off", "disabled"])
def test_disabled_values_mean_no_sql(raw: str) -> None:
    assert DatabaseTarget.parse(raw) is None


def test_postgres_url_is_normalised_to_psycopg() -> None:
    for raw in (
        "postgresql://user:s3cret@db.local:5432/qp",
        "postgres://user:s3cret@db.local:5432/qp",
    ):
        target = DatabaseTarget.parse(raw)
        assert target is not None
        assert target.is_postgres
        assert target.driver == "psycopg"
        assert "s3cret" not in target.safe_url
        assert target.location == "db.local:5432/qp"


def test_unsupported_driver_is_rejected() -> None:
    with pytest.raises(DatabaseConfigError):
        DatabaseTarget.parse("mysql+pymysql://u:p@localhost/db")
    with pytest.raises(DatabaseConfigError):
        DatabaseTarget.parse("this is not a url")


def test_relative_sqlite_path_resolves_under_project_root() -> None:
    target = DatabaseTarget.parse("sqlite:///./.cache/backend-test.db")
    assert target is not None and target.sqlite_path is not None
    assert target.sqlite_path == (PROJECT_ROOT / ".cache" / "backend-test.db").resolve()


@pytest.mark.parametrize("raw", ["sqlite://", "sqlite:///:memory:", "sqlite+pysqlite://"])
def test_sqlite_memory_target(raw: str) -> None:
    target = DatabaseTarget.parse(raw)
    assert target is not None
    assert target.is_memory and not target.persistent
    assert target.location == ":memory:"
    assert target.safe_url == "sqlite://"


def test_engine_options_differ_by_dialect() -> None:
    sqlite_opts = engine_options(DatabaseTarget.parse("sqlite://"))  # type: ignore[arg-type]
    assert sqlite_opts["poolclass"] is StaticPool
    assert sqlite_opts["connect_args"]["check_same_thread"] is False

    pg_opts = engine_options(DatabaseTarget.parse("postgresql://u:p@localhost:5432/qp"))  # type: ignore[arg-type]
    assert pg_opts["pool_pre_ping"] is True
    assert pg_opts["connect_args"]["connect_timeout"] == 3


def test_memory_backend_creates_schema_and_round_trips() -> None:
    backend = build_database("sqlite://")
    assert backend is not None
    try:
        assert backend.ensure_schema() == SCHEMA_VERSION
        assert backend.ensure_schema() == SCHEMA_VERSION  # 幂等

        tables = set(inspect(backend.engine).get_table_names())
        assert {"qp_assets", "qp_tracks", "qp_schema_meta"} <= tables

        with backend.session() as session:
            session.add(
                AssetRow(asset_id="factor:demo", asset_type="factor", name="demo", payload={"v": 1})
            )
        with backend.session() as session:
            row = session.get(AssetRow, "factor:demo")
            assert row is not None and row.payload == {"v": 1}

        assert backend.status()["available"] is True
        assert backend.describe()["dialect"] == "sqlite"
    finally:
        backend.close()


def test_sqlite_file_uses_wal_and_persists(tmp_path: Path) -> None:
    url = f"sqlite:///{(tmp_path / 'store.db').as_posix()}"
    first = build_database(url)
    assert first is not None
    try:
        first.ensure_schema()
        with first.engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            assert str(conn.exec_driver_sql("PRAGMA journal_mode").scalar()).lower() == "wal"
        with first.session() as session:
            session.add(
                AssetRow(asset_id="dataset:demo", asset_type="dataset", name="demo", payload={})
            )
    finally:
        first.close()

    second = build_database(url)
    assert second is not None
    try:
        with second.session() as session:
            assert session.get(AssetRow, "dataset:demo") is not None
    finally:
        second.close()


def test_schema_version_mismatch_is_fatal() -> None:
    backend = build_database("sqlite://")
    assert backend is not None
    try:
        ensure_schema(backend.engine)
        with backend.engine.begin() as conn:
            conn.execute(text("UPDATE qp_schema_meta SET version = 99 WHERE id = 1"))
        with pytest.raises(SchemaVersionError):
            ensure_schema(backend.engine)
    finally:
        backend.close()


def test_additive_upgrade_from_v1_to_current() -> None:
    """纯新增表必须自动补齐：v1 老库重启后能直接用，不用人工迁移。"""
    from app.db.models import ModelBenchmarkRow

    backend = build_database("sqlite://")
    assert backend is not None
    try:
        ensure_schema(backend.engine)
        # 模拟 v1 老库：删掉新表并把版本戳退回 1
        ModelBenchmarkRow.__table__.drop(bind=backend.engine)
        with backend.engine.begin() as conn:
            conn.execute(text("UPDATE qp_schema_meta SET version = 1 WHERE id = 1"))

        assert ensure_schema(backend.engine) == SCHEMA_VERSION
        with backend.engine.connect() as conn:
            tables = inspect(conn).get_table_names()
            version = conn.execute(text("SELECT version FROM qp_schema_meta")).scalar_one()
        assert "qp_model_benchmarks" in tables
        assert int(version) == SCHEMA_VERSION
    finally:
        backend.close()


def test_destructive_upgrade_without_migration_is_fatal(monkeypatch) -> None:
    """没登记迁移路径的版本差必须报错，不能悄悄建表了事。"""
    from app.db import schema as schema_mod

    backend = build_database("sqlite://")
    assert backend is not None
    try:
        ensure_schema(backend.engine)
        with backend.engine.begin() as conn:
            conn.execute(text("UPDATE qp_schema_meta SET version = 1 WHERE id = 1"))
        monkeypatch.setattr(schema_mod, "SCHEMA_VERSION", 3)
        monkeypatch.setattr(schema_mod, "ADDITIVE_MIGRATIONS", {1: ("qp_model_benchmarks",)})
        with pytest.raises(SchemaVersionError, match="人工迁移"):
            schema_mod.ensure_schema(backend.engine)
    finally:
        backend.close()


def test_configure_database_compat_layer() -> None:
    try:
        engine = configure_database("sqlite://")
        assert engine is not None
        init_db()
        with session_scope() as session:
            session.add(AssetRow(asset_id="universe:demo", asset_type="universe", name="d", payload={}))
        with session_scope() as session:
            assert session.get(AssetRow, "universe:demo") is not None
    finally:
        reset_database()


def test_strict_mode_refuses_silent_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_database_state()
    monkeypatch.setattr(settings, "database_url", "postgresql+psycopg://u:p@127.0.0.1:1/qp")
    monkeypatch.setattr(settings, "db_strict", True)
    try:
        with pytest.raises(DatabaseUnavailable):
            database_available()
    finally:
        reset_database_state()


def test_strict_unavailable_maps_to_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """严格模式下库不可达应是 503（可重试），不是 500（代码 bug）。"""
    from fastapi.testclient import TestClient

    from app.api.app import create_app
    from app.data.service import set_data_service
    from app.db.factories import reset_factories

    reset_database_state()
    reset_factories()
    set_data_service(None)
    monkeypatch.setattr(settings, "database_url", "postgresql+psycopg://u:p@127.0.0.1:1/qp")
    monkeypatch.setattr(settings, "db_strict", True)
    try:
        client = TestClient(create_app(), raise_server_exceptions=False)
        assert client.get("/api/v1/factors").status_code == 503
    finally:
        reset_database_state()
        reset_factories()
        set_data_service(None)
