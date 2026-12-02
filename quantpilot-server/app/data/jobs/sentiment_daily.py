"""P2-3 job: fetch events, score with LLM/fallback, write PIT sentiment facts."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from app.data.fundamentals.pit import align_published_at
from app.data.jobs.fundamentals_daily import _calendar_from_qlib
from app.data.lake import DEFAULT_LAKE_ROOT, write_partition
from app.data.sources.sentiment import SentimentSource, get_sentiment_source, score_sentiment


def run_sentiment_update(
    lake_root: str | Path = DEFAULT_LAKE_ROOT,
    symbols: list[str] | None = None,
    start: str = "2020-01-01",
    end: str | None = None,
    calendar: list[str] | None = None,
    source: SentimentSource | None = None,
    llm_provider: Any | None = None,
) -> dict[str, Any]:
    source = source or get_sentiment_source()
    symbols = symbols or ["SH600000"]
    end = end or date.today().isoformat()
    calendar = calendar if calendar is not None else _calendar_from_qlib()

    frames: list[pd.DataFrame] = []
    for symbol in symbols:
        frame = source.fetch(symbol, start, end)
        if frame is not None and not frame.empty:
            frames.append(frame)
    if not frames:
        return {"success": False, "error": "没有取到公告/舆情数据"}

    events = pd.concat(frames, ignore_index=True)
    aligned = align_published_at(events, calendar)
    scored = score_sentiment(aligned, llm_provider=llm_provider)
    scored = scored.rename(columns={"effective_trade_date": "trade_date"})
    scored = scored.drop(columns=["available_at"], errors="ignore")

    written = 0
    for trade_date, group in scored.groupby("trade_date"):
        write_partition(
            lake_root, "sentiment", trade_date,
            group.drop(columns=["trade_date"]),
        )
        written += 1
    return {
        "success": True,
        "source": source.name,
        "symbols": len(symbols),
        "events": len(scored),
        "partitions": written,
    }
