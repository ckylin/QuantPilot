"""Schema 版本与建表。

当前只做"建表 + 版本戳"，不做自动迁移：SQLite 与 PostgreSQL 的 DDL 差异太大，
强行自动改列会静默毁数据。约定如下：

- 任何结构变更都要把 ``SCHEMA_VERSION`` 加 1；
- **纯新增表**登记到 ``ADDITIVE_MIGRATIONS``，启动时自动补齐（幂等 ``create_all``）；
- 加列 / 改类型 / 删表一律不登记，版本不一致时启动即报错，交给人工迁移；
- 版本高于代码时永远报错（旧代码连新库是明确不支持的方向）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app.db.models import Base, SchemaMetaRow

# 1 = 初始结构（数据工坊资产/导入/任务/结果 + 观察期账本）
# 2 = 新增 qp_model_benchmarks（模型基准评测的实测记录）
SCHEMA_VERSION = 2

# 允许"只加表"的自动升级：from_version -> 该步新增的表名。
# 只能登记新增表；任何破坏性变更都不要写进来。
ADDITIVE_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: ("qp_model_benchmarks",),  # v1 -> v2
}


class SchemaVersionError(RuntimeError):
    """库里的 schema 版本与代码期望不一致。"""


def _read_version(engine: Engine) -> int | None:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT version FROM qp_schema_meta WHERE id = 1")
        ).first()
    return int(row[0]) if row is not None else None


def _load_all_models() -> None:
    """确保所有映射类都已注册到 ``Base.metadata``。

    观察期（Track）的模型在 ``app.tracking.models`` 里，只在用到 Track 时才被
    导入；若建表时不显式加载，新库会缺 ``qp_tracks`` 等表。
    """
    from app.db import models  # noqa: F401
    from app.tracking import models as tracking_models  # noqa: F401


def _table_names(engine: Engine) -> list[str]:
    return inspect(engine).get_table_names()


def _check_upgrade_path(current: int, target: int) -> None:
    """升级路径只允许纯新增表；遇到未知步骤直接拒绝，避免半升级状态。"""
    for version in range(current, target):
        if version not in ADDITIVE_MIGRATIONS:
            raise SchemaVersionError(
                f"数据库 schema 版本 {current} 低于代码要求的 {target}，"
                f"且 v{version} -> v{version + 1} 不是纯新增表迁移："
                "请先备份数据库，再按 docs/database-abstraction.md 执行人工迁移。"
            )


def ensure_schema(engine: Engine) -> int:
    """幂等建表并写入版本戳，返回当前 schema 版本。"""
    _load_all_models()

    current = _read_version(engine) if "qp_schema_meta" in _table_names(engine) else None

    if current is not None and current > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"数据库 schema 版本 {current} 高于代码支持的 {SCHEMA_VERSION}："
            "请升级服务端代码，不要用旧版本连接新库。"
        )
    if current is not None and current < SCHEMA_VERSION:
        # 先验证路径再动 DDL：不做"建了一半表又报错"的事。
        _check_upgrade_path(current, SCHEMA_VERSION)

    # 幂等：只创建缺失的表。纯新增表的升级正是靠这一步完成的。
    Base.metadata.create_all(bind=engine)

    with engine.begin() as conn:
        row = conn.execute(text("SELECT version FROM qp_schema_meta WHERE id = 1")).first()
        if row is None:
            try:
                conn.execute(
                    SchemaMetaRow.__table__.insert().values(
                        id=1, version=SCHEMA_VERSION, updated_at=datetime.now()
                    )
                )
            except IntegrityError:
                # 多 worker 同时首次启动：另一个进程已经写入了。
                existing = int(
                    conn.execute(
                        text("SELECT version FROM qp_schema_meta WHERE id = 1")
                    ).scalar_one()
                )
                if existing != SCHEMA_VERSION:
                    raise SchemaVersionError(
                        f"并发初始化时检测到版本 {existing}，期望 {SCHEMA_VERSION}"
                    )
        elif int(row[0]) < SCHEMA_VERSION:
            conn.execute(
                text("UPDATE qp_schema_meta SET version = :v, updated_at = :t WHERE id = 1"),
                {"v": SCHEMA_VERSION, "t": datetime.now()},
            )

    return SCHEMA_VERSION


def schema_version(engine: Engine) -> int | None:
    """只读查询当前版本；表不存在时返回 ``None``。"""
    try:
        return _read_version(engine)
    except Exception:
        return None


def schema_status(engine: Engine) -> dict[str, Any]:
    """给运维 CLI / 健康检查用的结构快照。"""
    return {
        "version": schema_version(engine),
        "expected_version": SCHEMA_VERSION,
        "tables": sorted(_table_names(engine)),
    }
