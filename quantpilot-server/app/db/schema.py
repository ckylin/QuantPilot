"""Schema 版本与建表。

当前只做"建表 + 版本戳"，不做自动迁移：SQLite 与 PostgreSQL 的 DDL 差异太大，
强行自动改列会静默毁数据。约定如下：

- 任何结构变更都要把 ``SCHEMA_VERSION`` 加 1；
- 版本不一致时启动即报错，提示执行对应迁移（后续接 alembic 时替换本模块的
  ``ensure_schema`` 实现即可，调用方无感）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app.db.models import Base, SchemaMetaRow

# 1 = 初始结构（数据工坊资产/导入/任务/结果 + 观察期账本）
SCHEMA_VERSION = 1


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


def ensure_schema(engine: Engine) -> int:
    """幂等建表并写入版本戳，返回当前 schema 版本。"""
    _load_all_models()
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
                current = SCHEMA_VERSION
            except IntegrityError:
                # 多 worker 同时首次启动：另一个进程已经写入了。
                current = int(
                    conn.execute(text("SELECT version FROM qp_schema_meta WHERE id = 1")).scalar_one()
                )
        else:
            current = int(row[0])

    if current > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"数据库 schema 版本 {current} 高于代码支持的 {SCHEMA_VERSION}："
            "请升级服务端代码，不要用旧版本连接新库。"
        )
    if current < SCHEMA_VERSION:
        raise SchemaVersionError(
            f"数据库 schema 版本 {current} 低于代码要求的 {SCHEMA_VERSION}："
            "结构变更需要执行迁移（见 app/db/schema.py），请先备份数据库。"
        )
    return current


def schema_version(engine: Engine) -> int | None:
    """只读查询当前版本；表不存在时返回 ``None``。"""
    try:
        return _read_version(engine)
    except Exception:
        return None


def schema_status(engine: Engine) -> dict[str, Any]:
    """给运维 CLI / 健康检查用的结构快照。"""
    inspector = inspect(engine)
    return {
        "version": schema_version(engine),
        "expected_version": SCHEMA_VERSION,
        "tables": sorted(inspector.get_table_names()),
    }
