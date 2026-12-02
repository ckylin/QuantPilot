"""把 L0 facts 导出为 qlib binary 字段（P2-5）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings
from app.data.export import export_factors_to_qlib
from app.data.lake import DEFAULT_LAKE_ROOT


def main() -> None:
    parser = argparse.ArgumentParser(description="Export L0 factors to qlib bin")
    parser.add_argument("--provider-uri", default=settings.qlib_provider_uri)
    parser.add_argument("--lake-root", default=str(DEFAULT_LAKE_ROOT))
    parser.add_argument("--fields", default="", help="逗号分隔；留空导出全部")
    parser.add_argument("--symbols", default="", help="逗号分隔；留空导出全部")
    args = parser.parse_args()

    result = export_factors_to_qlib(
        args.provider_uri,
        lake_root=args.lake_root,
        fields=[item for item in args.fields.split(",") if item] or None,
        symbols=[item for item in args.symbols.split(",") if item] or None,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
