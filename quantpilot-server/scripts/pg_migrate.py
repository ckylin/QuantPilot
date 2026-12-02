#!/usr/bin/env python
"""SQLite -> PostgreSQL 存量数据迁移（对应 docs/database-abstraction.md §5）。

这是 §5.2 / §5.3 / §5.4 三段代码的可执行版本，把"复制、修序列、核对"
收敛成一次带校验的运行：

    python scripts/pg_migrate.py --target "postgresql+psycopg://u:p@host:5432/quantpilot"
    python scripts/pg_migrate.py --target ... --truncate --yes   # 目标已有数据时
    python scripts/pg_migrate.py --target ... --verify-only      # 只核对行数
    python scripts/pg_migrate.py --target ... --dry-run          # 只打印计划

安全约定：
  * 目标库业务表非空时**默认拒绝执行**，必须显式 `--truncate --yes`；
  * `qp_schema_meta` 永不复制——目标库建表时已写入自己的版本戳；
  * 复制后自动修复 PG 自增序列，再逐表核对行数，不一致返回退出码 3。

退出码：0 成功；1 参数/环境错误；2 目标非空且未显式清空；3 行数不一致。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from sqlalchemy import (
    Engine,
    Integer,
    create_engine,
    func,
    select,
    text,
)

SERVER_DIR = Path(__file__).resolve().parent.parent
# 直接 `python scripts/pg_migrate.py` 运行时 sys.path[0] 是 scripts/，
# 补上项目根目录才能 import app.*
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app.db.backend import DatabaseTarget  # noqa: E402

DEFAULT_SOURCE = SERVER_DIR / ".cache" / "quantpilot.db"

# 目标库自己维护，复制会造成主键冲突
SKIP_TABLES = {"qp_schema_meta"}


# ---------------------------------------------------------------------------
# 参数归一化
# ---------------------------------------------------------------------------
def resolve(value: str, label: str) -> DatabaseTarget:
    """用后端抽象层统一解析，复用 postgres:// 归一化与 SQLite 路径解析。"""
    if not value or not value.strip():
        raise SystemExit(f"缺少{label}连接串")
    path_hint = Path(value)
    if "://" not in value:
        path_hint = path_hint if path_hint.is_absolute() else SERVER_DIR / path_hint
        value = "sqlite:///" + path_hint.as_posix()
    try:
        target = DatabaseTarget.parse(value)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"{label}无法解析：{type(exc).__name__}: {exc}")
    if target is None:
        raise SystemExit(f"{label}不能是 none / 空值")
    return target


def make_engine(target: DatabaseTarget, **kwargs) -> Engine:
    return create_engine(
        target.url.render_as_string(hide_password=False), **kwargs
    )


def load_tables() -> list:
    """加载全部映射表，按外键依赖排序（父表在前）。"""
    from app.db.models import Base  # noqa: F401
    import app.tracking.models  # noqa: F401  Track 的 6 张表靠它注册

    return [t for t in Base.metadata.sorted_tables if t.name not in SKIP_TABLES]


# ---------------------------------------------------------------------------
# 目标库状态
# ---------------------------------------------------------------------------
def count_rows(engine: Engine, table) -> int:
    with engine.connect() as conn:
        return int(conn.execute(select(func.count()).select_from(table)).scalar() or 0)


def non_empty_tables(engine: Engine, tables: list) -> list[tuple[str, int]]:
    return [(t.name, n) for t in tables if (n := count_rows(engine, t)) > 0]


def truncate_target(engine: Engine, tables: list) -> None:
    """清空目标业务表。逆依赖顺序删，PG 额外重启自增序列。"""
    dialect = engine.dialect.name
    with engine.begin() as conn:
        for table in reversed(tables):
            if dialect == "postgresql":
                conn.execute(text(f'TRUNCATE TABLE "{table.name}" RESTART IDENTITY CASCADE'))
            else:
                conn.execute(table.delete())
                try:
                    conn.execute(
                        text("DELETE FROM sqlite_sequence WHERE name = :n"),
                        {"n": table.name},
                    )
                except Exception:
                    # 没有 AUTOINCREMENT 的表不存在 sqlite_sequence 记录
                    pass


# ---------------------------------------------------------------------------
# 复制
# ---------------------------------------------------------------------------
def copy_tables(src: Engine, dst: Engine, tables: list, batch: int) -> dict[str, int]:
    copied: dict[str, int] = {}
    with src.connect() as s, dst.begin() as d:
        for table in tables:
            n = 0
            for chunk in s.execute(select(table)).partitions(batch):
                rows = [dict(r._mapping) for r in chunk]
                if rows:
                    d.execute(table.insert(), rows)
                    n += len(rows)
            copied[table.name] = n
    return copied


def fix_sequences(target: Engine, tables: list) -> list[tuple[str, str, int | None]]:
    """把 PG 自增序列推到 MAX(id)。显式插入主键不会推进序列。"""
    if target.dialect.name != "postgresql":
        return []

    fixed: list[tuple[str, str, int | None]] = []
    with target.begin() as conn:
        for table in tables:
            for column in table.primary_key.columns:
                if not isinstance(column.type, Integer):
                    continue
                seq = conn.execute(
                    text("SELECT pg_get_serial_sequence(:t, :c)"),
                    {"t": table.name, "c": column.name},
                ).scalar()
                if not seq:
                    continue
                max_value = conn.execute(select(func.max(column))).scalar()
                if max_value is None:
                    conn.execute(text("SELECT setval(:s, 1, false)"), {"s": seq})
                else:
                    conn.execute(
                        text("SELECT setval(:s, :v)"), {"s": seq, "v": int(max_value)}
                    )
                fixed.append((table.name, column.name, max_value))
    return fixed


def verify(src: Engine, dst: Engine, tables: list) -> tuple[bool, list[tuple[str, int, int]]]:
    rows: list[tuple[str, int, int]] = []
    ok = True
    for table in tables:
        a = count_rows(src, table)
        b = count_rows(dst, table)
        rows.append((table.name, a, b))
        if a != b:
            ok = False
    return ok, rows


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(
        description="SQLite -> PostgreSQL 存量数据迁移（带清空、序列修复与行数核对）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--source", default=str(DEFAULT_SOURCE),
                    help=f"源 SQLite 库（默认 {DEFAULT_SOURCE.name}）")
    ap.add_argument("--target", default=os.environ.get("QP_DATABASE_URL", ""),
                    help="目标库连接串（默认取 QP_DATABASE_URL）")
    ap.add_argument("--truncate", action="store_true", help="复制前清空目标业务表")
    ap.add_argument("--yes", action="store_true", help="与 --truncate 搭配，跳过确认")
    ap.add_argument("--verify-only", action="store_true", help="只核对行数，不写数据")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划")
    ap.add_argument("--batch", type=int, default=500, help="每批行数（默认 500）")
    args = ap.parse_args()

    source = resolve(args.source, "源库")
    target = resolve(args.target, "目标库")

    if source.is_sqlite and (not source.sqlite_path or not source.sqlite_path.exists()):
        return fail(f"源库不存在：{source.sqlite_path}\n"
                    "先启动过一次服务，或用 --source 指定实际的 .db 文件")

    if target.is_sqlite and not args.verify_only:
        print("!! 目标也是 SQLite——本脚本用于跨库迁移，同构复制仅建议配合 --verify-only 使用。",
              file=sys.stderr)

    tables = load_tables()
    src = make_engine(source)
    dst = make_engine(target, pool_pre_ping=True)

    print(f"源    : {source.safe_url}")
    print(f"目标  : {target.safe_url}")
    print(f"表数量: {len(tables)}（已排除 {', '.join(sorted(SKIP_TABLES))}）")
    print()

    if args.verify_only:
        ok, rows = verify(src, dst, tables)
        print_report(rows)
        return 0 if ok else 3

    # 建表（幂等）；目标为 PG 时顺便校验 schema 版本
    from app.db.schema import ensure_schema

    try:
        ensure_schema(dst)
    except Exception as exc:  # noqa: BLE001
        return fail(f"目标库建表/版本校验失败：{type(exc).__name__}: {exc}")

    busy = non_empty_tables(dst, tables)
    if busy and not args.truncate:
        print("目标库已有数据，拒绝重复插入（会撞主键）：", file=sys.stderr)
        for name, n in busy:
            print(f"  {name:24s} {n} 行", file=sys.stderr)
        print("\n确认要覆盖就加：--truncate --yes", file=sys.stderr)
        return 2

    if args.dry_run:
        plan = "清空目标业务表 -> " if args.truncate else ""
        print(f"[dry-run] 将执行：{plan}逐表复制 {len(tables)} 张表，"
              f"然后修序列并核对行数。未写入任何数据。")
        return 0

    if busy:
        if not args.yes:
            return fail("--truncate 需要同时给 --yes 确认")
        print(f"清空目标 {len(busy)} 张非空表…")
        truncate_target(dst, tables)
        print("已清空\n")

    print("复制中…")
    copied = copy_tables(src, dst, tables, args.batch)
    for name, n in copied.items():
        print(f"  {name:24s} {n:6d}")
    print()

    fixed = fix_sequences(dst, tables)
    if fixed:
        print("自增序列：")
        for name, column, max_value in fixed:
            print(f"  {name}.{column} -> setval({max_value if max_value is not None else 1})")
        print()
    elif dst.dialect.name == "postgresql":
        print("自增序列：无需修复（无自增主键）\n")

    ok, rows = verify(src, dst, tables)
    print_report(rows)
    if not ok:
        print("\n行数不一致，先别启动服务：检查源库是否有写入，或目标库是否被其他进程改动。",
              file=sys.stderr)
        return 3
    print("\n迁移完成，全部行数一致。启动服务前记得确认 .env 已指向目标库。")
    return 0


def print_report(rows: list[tuple[str, int, int]]) -> None:
    print(f"{'':3s}{'表':26s}{'源':>8s}{'目标':>8s}")
    for name, a, b in rows:
        print(f"{'OK ' if a == b else 'BAD'} {name:24s}{a:8d}{b:8d}")


def fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
