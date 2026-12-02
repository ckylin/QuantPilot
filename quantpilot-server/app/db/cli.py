"""数据库运维 CLI。

    python -m app.db.cli status          # 后端、可达性、schema 版本、表清单
    python -m app.db.cli init-db         # 建表并写入 schema 版本
    python -m app.db.cli init-db --seed  # 建表 + 灌入预置数据资产（幂等）
    python -m app.db.cli url             # 打印生效配置（密码已打码）

退出码：0 正常；1 未启用数据库；2 数据库不可达。
"""

from __future__ import annotations

import argparse
import json

from app.db.backend import get_database
from app.db.schema import schema_status


def cmd_status() -> int:
    backend = get_database()
    if backend is None:
        print("数据库：未启用（QP_DATABASE_URL=none），当前使用内存仓储，重启即丢。")
        return 1

    info = backend.describe()
    ok = backend.is_available()
    print(f"方言    : {info['dialect']}（驱动 {info['driver']}）")
    print(f"地址    : {info['url']}")
    print(f"位置    : {info['location']}")
    print(f"持久化  : {'是' if info['persistent'] else '否（内存）'}")
    print(f"连接池  : {info['pool']}")
    print(f"可达    : {'是' if ok else '否 — ' + backend.failure}")
    if ok:
        status = schema_status(backend.engine)
        print(f"schema  : v{status['version']}（代码要求 v{status['expected_version']}）")
        print(f"表数量  : {len(status['tables'])}")
        print("表清单  : " + ", ".join(status["tables"]))
    return 0 if ok else 2


def cmd_url() -> int:
    backend = get_database()
    if backend is None:
        print("none")
        return 1
    print(json.dumps(backend.describe(), ensure_ascii=False))
    return 0


def cmd_init_db(seed: bool) -> int:
    backend = get_database()
    if backend is None:
        raise SystemExit("未启用数据库：请设置 QP_DATABASE_URL（见 .env.example）")
    version = backend.ensure_schema()
    print(f"数据库表已就绪（schema v{version}）：{backend.target.safe_url}")
    if seed:
        from app.data.seed import seed_catalog
        from app.db.factories import build_data_service

        seed_catalog(build_data_service())
        print("种子数据已写入（幂等）")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="QuantPilot 数据库工具")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="查看后端状态")
    sub.add_parser("url", help="打印生效的连接信息（密码打码）")
    p = sub.add_parser("init-db", help="建表并校验 schema 版本")
    p.add_argument("--seed", action="store_true", help="灌入预置数据资产")
    args = parser.parse_args()

    if args.command == "status":
        raise SystemExit(cmd_status())
    if args.command == "url":
        raise SystemExit(cmd_url())
    if args.command == "init-db":
        raise SystemExit(cmd_init_db(args.seed))


if __name__ == "__main__":
    main()
