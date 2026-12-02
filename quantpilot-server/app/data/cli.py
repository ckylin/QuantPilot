"""Command line entry points for data operations."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QuantPilot data utilities")
    sub = parser.add_subparsers(dest="command", required=True)

    snap = sub.add_parser("snapshot", help="生成数据快照 manifest")
    snap.add_argument("--provider-uri", required=True)
    snap.add_argument("--source", default="local")
    snap.add_argument("--output", default=None)

    check = sub.add_parser("check-qlib", help="检查 qlib 数据目录健康度")
    check.add_argument("--provider-uri", required=True)
    check.add_argument("--manifest", default=None)
    check.add_argument("--today", default=None)
    check.add_argument("--warn-days", type=int, default=1)
    check.add_argument("--block-days", type=int, default=3)

    fin = sub.add_parser("check-financials", help="检查财报 PIT 数据")
    fin.add_argument("--path", required=True, help="filings/facts Parquet 文件或目录")

    args = parser.parse_args(argv)

    if args.command == "snapshot":
        from app.data.snapshot import write_manifest

        path = write_manifest(args.provider_uri, source=args.source, output=args.output)
        print(f"已写入快照 manifest: {path}")
        return 0

    if args.command == "check-qlib":
        from app.data.quality import check_qlib
        from app.data.snapshot import load_manifest

        manifest = None
        try:
            manifest = load_manifest(args.provider_uri, args.manifest)
        except (OSError, ValueError):
            pass
        today = date.fromisoformat(args.today) if args.today else None
        report = check_qlib(
            args.provider_uri,
            manifest=manifest,
            today=today,
            warn_days=args.warn_days,
            block_days=args.block_days,
        )
        print(json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0 if report.passed else 2

    if args.command == "check-financials":
        from app.data.quality import check_financials

        path = Path(args.path)
        frame = pd.read_parquet(path)
        report = check_financials(frame)
        print(json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0 if report.passed else 2

    return 1


if __name__ == "__main__":
    sys.exit(main())
