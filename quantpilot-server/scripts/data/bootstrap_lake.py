"""从现有 qlib binary 一次性回灌 L0 Parquet 真源。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings
from app.data.lake import DEFAULT_LAKE_ROOT, bootstrap_from_qlib


def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap L0 lake from qlib bin")
    parser.add_argument("--provider-uri", default=settings.qlib_provider_uri)
    parser.add_argument("--lake-root", default=str(DEFAULT_LAKE_ROOT))
    parser.add_argument("--start", default="2000-01-01")
    parser.add_argument("--end", default=None)
    args = parser.parse_args()

    count = bootstrap_from_qlib(
        args.provider_uri,
        lake_root=args.lake_root,
        start=args.start,
        end=args.end,
    )
    print(f"已回灌 {count} 个交易日分区到 {args.lake_root}")


if __name__ == "__main__":
    main()
