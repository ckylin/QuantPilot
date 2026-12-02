"""P2-1 job: fetch financial statements, align PIT, derive facts, write L0."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from app.core.config import settings
from app.data.fundamentals.derive import derive_metrics
from app.data.fundamentals.pit import pit_align_financials
from app.data.lake import (
    DEFAULT_LAKE_ROOT,
    merge_facts_partition,
    read_partition,
    write_partition,
)
from app.data.quality import check_financials
from app.data.sources.fundamentals import FinancialSource, get_financial_source


def _symbols_from_status(lake_root: str | Path) -> list[str]:
    status = read_partition(lake_root, "status")
    if status.empty or "symbol" not in status.columns:
        return []
    return sorted(set(status["symbol"].astype(str)))


def _calendar_from_qlib() -> list[str]:
    path = Path(settings.qlib_provider_uri) / "calendars" / "day.txt"
    if not path.is_file():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
        if line.strip()
    ]


def run_fundamentals_update(
    lake_root: str | Path = DEFAULT_LAKE_ROOT,
    source: FinancialSource | None = None,
    symbols: list[str] | None = None,
    start: str = "2000-01-01",
    end: str | None = None,
    calendar: list[str] | None = None,
) -> dict[str, Any]:
    source = source or get_financial_source()
    symbols = symbols or _symbols_from_status(lake_root) or ["SH600000"]
    end = end or date.today().isoformat()
    calendar = calendar if calendar is not None else _calendar_from_qlib()

    frames: list[pd.DataFrame] = []
    for symbol in symbols:
        try:
            raw = source.fetch_statements(symbol, start, end)
        except Exception as exc:
            return {"success": False, "error": f"{symbol} 拉取失败: {exc}"}
        if raw is not None and not raw.empty:
            frames.append(raw)

    if not frames:
        return {"success": False, "error": "没有取到任何财报数据", "symbols": len(symbols)}

    filings = pit_align_financials(pd.concat(frames, ignore_index=True), calendar)
    report = check_financials(filings, calendar=calendar or None)
    if not report.passed:
        failed = [f"{c.name}: {c.detail}" for c in report.checks
                  if not c.passed and c.severity == "error"]
        return {"success": False, "error": "财报 PIT 门禁未通过: " + "; ".join(failed)}

    facts = derive_metrics(filings)
    written = 0
    for trade_date, group in facts.groupby("trade_date"):
        merge_facts_partition(
            lake_root, trade_date,
            group.drop(columns=["trade_date"], errors="ignore"),
        )
        written += 1

    return {
        "success": True,
        "source": source.name,
        "symbols": len(symbols),
        "filings": len(filings),
        "facts": len(facts),
        "partitions": written,
    }


def _main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="运行财报 PIT 日更")
    parser.add_argument("--lake-root", default=str(DEFAULT_LAKE_ROOT))
    parser.add_argument("--source", default=None)
    parser.add_argument("--symbols", default="", help="逗号分隔；留空则从 status 分区推断")
    parser.add_argument("--start", default="2000-01-01")
    parser.add_argument("--end", default=None)
    args = parser.parse_args()

    source = get_financial_source(args.source) if args.source else None
    symbols = [item for item in args.symbols.split(",") if item] or None
    result = run_fundamentals_update(
        args.lake_root, source=source, symbols=symbols, start=args.start, end=args.end
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result["success"] else 1)


if __name__ == "__main__":
    _main()
