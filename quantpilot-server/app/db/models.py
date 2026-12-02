"""SQLAlchemy models for the DataFoundry backend.

同一套模型同时跑 SQLite（默认）与 PostgreSQL：``json_type()`` 会在 PG 上自动
换成 ``JSONB``（可建 GIN 索引、按键去重），在 SQLite 上仍是普通 JSON。
方言选择由 ``app.db.backend`` 决定，模型层不感知 ``QP_DATABASE_URL``。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, Float, Index, Integer, LargeBinary, MetaData, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 显式约束命名：跨方言一致，后续接 alembic 做迁移时不用猜自动生成的名字。
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def json_type() -> JSON:
    """JSON 列类型：SQLite → JSON，PostgreSQL → JSONB。"""
    return JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class AssetRow(Base):
    """One versioned data asset (datasource / universe / factor / dataset)."""

    __tablename__ = "qp_assets"

    asset_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    asset_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active", index=True)
    owner: Mapped[str] = mapped_column(String(80), nullable=False, default="system")
    version: Mapped[str] = mapped_column(String(32), nullable=False, default="1.0")
    payload: Mapped[dict] = mapped_column(json_type(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.now, onupdate=datetime.now
    )


class QualityRow(Base):
    """Latest quality report for an asset."""

    __tablename__ = "qp_quality_reports"

    asset_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    passed: Mapped[bool] = mapped_column(nullable=False, default=True, index=True)
    report: Mapped[dict] = mapped_column(json_type(), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)


class LineageRow(Base):
    """Directed edge: from_asset produced to_asset."""

    __tablename__ = "qp_lineage_edges"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    from_asset: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    to_asset: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    relation: Mapped[str] = mapped_column(String(32), nullable=False, default="derived")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)


Index("ix_qp_lineage_pair", LineageRow.from_asset, LineageRow.to_asset)


class ImportBatchRow(Base):
    """A CSV import together with its validation / review lifecycle."""

    __tablename__ = "qp_import_batches"

    batch_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    owner: Mapped[str] = mapped_column(String(80), nullable=False, default="user")
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="csv_upload")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="uploaded", index=True)
    source_asset_id: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    published_asset_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    row_count: Mapped[int] = mapped_column(nullable=False, default=0)
    columns: Mapped[list] = mapped_column(json_type(), nullable=False, default=list)
    profile: Mapped[dict] = mapped_column(json_type(), nullable=False, default=dict)
    preview: Mapped[list] = mapped_column(json_type(), nullable=False, default=list)
    quality_report: Mapped[dict] = mapped_column(json_type(), nullable=False, default=dict)
    source_payload: Mapped[dict] = mapped_column(json_type(), nullable=False, default=dict)
    raw_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    normalized_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    submitter: Mapped[str | None] = mapped_column(String(80), nullable=True)
    reviewer: Mapped[str | None] = mapped_column(String(80), nullable=True)
    review_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.now, onupdate=datetime.now
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


Index("ix_qp_import_status_owner", ImportBatchRow.status, ImportBatchRow.owner)


class TaskRow(Base):
    """Persistent task state (W10) — survives service restarts."""

    __tablename__ = "qp_tasks"

    task_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    intent: Mapped[str] = mapped_column(Text, nullable=False, default="")
    spec: Mapped[dict] = mapped_column(json_type(), nullable=False, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    progress: Mapped[int] = mapped_column(nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.now, onupdate=datetime.now
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class StrategyResultRow(Base):
    """Backtest result bound to a data snapshot and integrity version."""

    __tablename__ = "qp_strategy_results"

    strategy_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    intent: Mapped[str] = mapped_column(Text, nullable=False, default="")
    spec: Mapped[dict] = mapped_column(json_type(), nullable=False, default=dict)
    result: Mapped[dict] = mapped_column(json_type(), nullable=False, default=dict)
    data_snapshot_id: Mapped[str] = mapped_column(
        String(80), nullable=False, default="unknown", index=True
    )
    integrity_version: Mapped[str] = mapped_column(
        String(32), nullable=False, default="legacy", index=True
    )
    favorite: Mapped[bool] = mapped_column(nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)


Index("ix_qp_results_snapshot", StrategyResultRow.data_snapshot_id, StrategyResultRow.integrity_version)


class SchemaMetaRow(Base):
    """Schema 版本戳：一行（id=1），用于启动自检与迁移判定。"""

    __tablename__ = "qp_schema_meta"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    version: Mapped[int] = mapped_column(nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)


class ModelBenchmarkRow(Base):
    """模型基准评测的实测记录（append-only，历史留痕）。

    每次评测新增一行而不是覆盖：绩效随时间/数据版本变化，能回看"当时测出多少"
    才能判断模型是真的退化了，还是数据换了。
    """

    __tablename__ = "qp_model_benchmarks"

    benchmark_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    model_id: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    dataset_ref: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    params: Mapped[dict] = mapped_column(json_type(), nullable=False, default=dict)

    ic_mean: Mapped[float | None] = mapped_column(Float, nullable=True)
    ic_std: Mapped[float | None] = mapped_column(Float, nullable=True)
    ir: Mapped[float | None] = mapped_column(Float, nullable=True)
    rank_ic_mean: Mapped[float | None] = mapped_column(Float, nullable=True)
    fit_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    n_samples: Mapped[int | None] = mapped_column(Integer, nullable=True)

    passed: Mapped[bool] = mapped_column(nullable=False, default=False)
    reasons: Mapped[dict] = mapped_column(json_type(), nullable=False, default=dict)
    runner: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    data_snapshot_id: Mapped[str] = mapped_column(String(80), nullable=False, default="unknown")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.now, index=True
    )


Index("ix_qp_model_benchmarks_model_time", ModelBenchmarkRow.model_id, ModelBenchmarkRow.created_at)
