"""模型基准评测结果的持久化与注册表回填。

设计要点：

* **append-only**：每次评测插入一行，不覆盖历史。绩效随数据版本变化，回看
  "当时测出多少"才能区分模型退化与数据换代。
* **实测值必须可追溯**：记录里带 dataset_ref / params / runner / 数据快照 id，
  脱离这些上下文的数字没有比较意义。
* **存储可选**：数据库不可用时回落进程内存储（评测仍能跑通，重启即丢），
  与 DataFoundry 的仓储策略保持一致。
"""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models.schemas import ModelPerformance

logger = logging.getLogger(__name__)


@dataclass
class BenchmarkRecord:
    """一次基准评测的完整留痕。"""

    model_id: str
    performance: ModelPerformance
    dataset_ref: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    passed: bool = False
    reasons: list[str] = field(default_factory=list)
    runner: str = ""
    data_snapshot_id: str = "unknown"
    created_at: datetime = field(default_factory=datetime.now)
    benchmark_id: str = ""

    def ensure_id(self) -> str:
        if not self.benchmark_id:
            stamp = self.created_at.strftime("%Y%m%d%H%M%S")
            self.benchmark_id = f"{self.model_id}-{stamp}-{uuid.uuid4().hex[:6]}"
        return self.benchmark_id


class BenchmarkStore(Protocol):
    def save(self, record: BenchmarkRecord) -> str: ...
    def latest(self, model_id: str) -> BenchmarkRecord | None: ...
    def latest_all(self) -> list[BenchmarkRecord]: ...
    def history(self, model_id: str | None = None, limit: int = 50) -> list[BenchmarkRecord]: ...
    def clear(self) -> None: ...


# ---------------------------------------------------------------- 内存实现


class MemoryBenchmarkStore:
    """进程内存储：无数据库时的兜底，语义与 SQL 版一致。"""

    def __init__(self) -> None:
        self._records: list[BenchmarkRecord] = []
        self._lock = threading.RLock()

    def save(self, record: BenchmarkRecord) -> str:
        with self._lock:
            self._records.append(record)
            return record.ensure_id()

    def latest(self, model_id: str) -> BenchmarkRecord | None:
        with self._lock:
            hits = [r for r in self._records if r.model_id == model_id]
        return max(hits, key=lambda r: r.created_at) if hits else None

    def latest_all(self) -> list[BenchmarkRecord]:
        with self._lock:
            records = list(self._records)
        newest: dict[str, BenchmarkRecord] = {}
        for r in records:
            cur = newest.get(r.model_id)
            if cur is None or r.created_at >= cur.created_at:
                newest[r.model_id] = r
        return sorted(newest.values(), key=lambda r: r.model_id)

    def history(self, model_id: str | None = None, limit: int = 50) -> list[BenchmarkRecord]:
        with self._lock:
            records = [r for r in self._records if model_id is None or r.model_id == model_id]
        records.sort(key=lambda r: r.created_at, reverse=True)
        return records[:limit]

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


# ---------------------------------------------------------------- SQL 实现


def _row_to_record(row: Any) -> BenchmarkRecord:
    return BenchmarkRecord(
        benchmark_id=row.benchmark_id,
        model_id=row.model_id,
        dataset_ref=row.dataset_ref or "",
        params=dict(row.params or {}),
        passed=bool(row.passed),
        reasons=list(row.reasons or []),
        runner=row.runner or "",
        data_snapshot_id=row.data_snapshot_id or "unknown",
        created_at=row.created_at,
        performance=ModelPerformance(
            ic_mean=row.ic_mean,
            ic_std=row.ic_std,
            ir=row.ir,
            rank_ic_mean=row.rank_ic_mean,
            fit_seconds=row.fit_seconds,
            n_samples=row.n_samples,
            benchmark=row.dataset_ref or None,
            evaluated_at=row.created_at,
            source="benchmarked",
        ),
    )


class SqlBenchmarkStore:
    """SQLAlchemy 实现：SQLite 与 PostgreSQL 共用。"""

    def __init__(self, session_factory: sessionmaker[Session]):
        self._session_factory = session_factory

    def save(self, record: BenchmarkRecord) -> str:
        from app.db.models import ModelBenchmarkRow

        benchmark_id = record.ensure_id()
        perf = record.performance
        if perf.source != "benchmarked":
            raise ValueError("只有 source=benchmarked 的绩效可以入库")
        row = ModelBenchmarkRow(
            benchmark_id=benchmark_id,
            model_id=record.model_id,
            dataset_ref=record.dataset_ref,
            params=dict(record.params or {}),
            ic_mean=perf.ic_mean,
            ic_std=perf.ic_std,
            ir=perf.ir,
            rank_ic_mean=perf.rank_ic_mean,
            fit_seconds=perf.fit_seconds,
            n_samples=perf.n_samples,
            passed=record.passed,
            reasons={"items": list(record.reasons)},
            runner=record.runner,
            data_snapshot_id=record.data_snapshot_id,
            created_at=record.created_at,
        )
        with self._session_factory() as session:
            session.add(row)
            session.commit()
        return benchmark_id

    def latest(self, model_id: str) -> BenchmarkRecord | None:
        from app.db.models import ModelBenchmarkRow

        with self._session_factory() as session:
            row = session.execute(
                select(ModelBenchmarkRow)
                .where(ModelBenchmarkRow.model_id == model_id)
                .order_by(ModelBenchmarkRow.created_at.desc())
                .limit(1)
            ).scalars().first()
        return _row_to_record(row) if row is not None else None

    def latest_all(self) -> list[BenchmarkRecord]:
        from app.db.models import ModelBenchmarkRow

        with self._session_factory() as session:
            rows = session.execute(
                select(ModelBenchmarkRow).order_by(ModelBenchmarkRow.created_at.desc())
            ).scalars().all()
        newest: dict[str, BenchmarkRecord] = {}
        for row in rows:  # 已按时间倒序，首次出现的就是最新
            newest.setdefault(row.model_id, _row_to_record(row))
        return [newest[k] for k in sorted(newest)]

    def history(self, model_id: str | None = None, limit: int = 50) -> list[BenchmarkRecord]:
        from app.db.models import ModelBenchmarkRow

        stmt = select(ModelBenchmarkRow).order_by(ModelBenchmarkRow.created_at.desc()).limit(limit)
        if model_id is not None:
            stmt = stmt.where(ModelBenchmarkRow.model_id == model_id)
        with self._session_factory() as session:
            rows = session.execute(stmt).scalars().all()
        return [_row_to_record(r) for r in rows]

    def clear(self) -> None:
        from app.db.models import ModelBenchmarkRow

        with self._session_factory() as session:
            session.query(ModelBenchmarkRow).delete()
            session.commit()


# ---------------------------------------------------------------- 装配


_memory_store: MemoryBenchmarkStore | None = None


def get_benchmark_store() -> BenchmarkStore:
    """有库走库，没库走内存。strict 模式下库不可达会抛 DatabaseUnavailable。"""
    global _memory_store
    from app.db.backend import database_available, get_database

    if database_available():
        backend = get_database()
        if backend is not None:
            backend.ensure_schema()
            return SqlBenchmarkStore(backend.session_factory)
    if _memory_store is None:
        _memory_store = MemoryBenchmarkStore()
    return _memory_store


def reset_benchmark_store() -> None:
    """测试辅助：丢弃内存单例（不动数据库里的记录）。"""
    global _memory_store
    _memory_store = None


def apply_records(registry: Any, records: list[BenchmarkRecord]) -> int:
    """把实测记录回填到注册表，返回成功回填的条数。"""
    applied = 0
    for rec in records:
        try:
            registry.apply_benchmark(rec.model_id, rec.performance)
            applied += 1
        except KeyError:
            # 记录里的模型已从注册表移除：历史留着即可，不影响启动。
            logger.debug("跳过已移除模型的评测记录: %s", rec.model_id)
    return applied
