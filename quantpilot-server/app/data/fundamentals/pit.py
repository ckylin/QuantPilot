"""Point-in-time alignment for financial statements.

公告多发生在收盘后，因此生效日取"公告日之后的下一个交易日"，
比裸的 max(report_period, available_date) 更保守，杜绝偷价。
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import date, timedelta
from typing import Any

import pandas as pd


def add_available_at(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if "f_ann_date" not in out.columns and "ann_date" not in out.columns:
        raise ValueError("财报原始数据缺少公告日字段")
    actual = (
        pd.to_datetime(out["f_ann_date"], errors="coerce")
        if "f_ann_date" in out.columns else pd.Series(None, index=out.index)
    )
    planned = (
        pd.to_datetime(out["ann_date"], errors="coerce")
        if "ann_date" in out.columns else pd.Series(None, index=out.index)
    )
    out["available_at"] = pd.to_datetime(actual).fillna(pd.to_datetime(planned))
    if "report_period" in out.columns:
        out["report_period"] = pd.to_datetime(out["report_period"], errors="coerce")
    return out


def _calendar_dates(calendar: Any) -> list[date]:
    dates: list[date] = []
    for item in calendar:
        try:
            dates.append(date.fromisoformat(str(item)[:10]))
        except ValueError:
            continue
    return sorted(set(dates))


def _next_trading_day(available: date, calendar: list[date]) -> date:
    index = bisect_right(calendar, available)
    if index < len(calendar):
        return calendar[index]
    candidate = available + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


def pit_align_financials(df: pd.DataFrame, calendar: Any) -> pd.DataFrame:
    out = add_available_at(df)
    cal = _calendar_dates(calendar)
    out["effective_trade_date"] = out["available_at"].map(
        lambda value: _next_trading_day(value.date(), cal).isoformat()
        if pd.notna(value) else None
    )
    out["available_at"] = out["available_at"].dt.strftime("%Y-%m-%d")
    if "report_period" in out.columns:
        out["report_period"] = out["report_period"].dt.strftime("%Y-%m-%d")
    return out


def align_published_at(df: pd.DataFrame, calendar: Any,
                       column: str = "published_at") -> pd.DataFrame:
    """PIT-align event data that only has a publication timestamp."""
    out = df.copy()
    out["available_at"] = pd.to_datetime(out[column], errors="coerce")
    cal = _calendar_dates(calendar)
    out["effective_trade_date"] = out["available_at"].map(
        lambda value: _next_trading_day(value.date(), cal).isoformat()
        if pd.notna(value) else None
    )
    out["available_at"] = out["available_at"].dt.strftime("%Y-%m-%d")
    return out


def asof_facts(filings: pd.DataFrame, trade_date: Any,
               fields: list[str] | None = None) -> pd.DataFrame:
    """Latest PIT-visible filing row per symbol on a given trade date."""
    cutoff = str(trade_date)[:10]
    visible = filings[
        filings["effective_trade_date"].astype(str) <= cutoff
    ].copy()
    if visible.empty:
        return pd.DataFrame(columns=["trade_date", "symbol", "field", "value"])

    if "available_at" not in visible.columns:
        if "f_ann_date" in visible.columns:
            visible["available_at"] = visible["f_ann_date"]
        elif "ann_date" in visible.columns:
            visible["available_at"] = visible["ann_date"]
        else:
            visible["available_at"] = visible["effective_trade_date"]

    visible["_flag"] = (
        visible.get("update_flag", pd.Series("0", index=visible.index)).astype(str) == "1"
    ).astype(int)
    sort_cols = ["symbol", "available_at", "_flag"]
    if "ingested_at" in visible.columns:
        sort_cols.append("ingested_at")
    visible = visible.sort_values(sort_cols).drop_duplicates("symbol", keep="last")

    field_names = fields or [
        column for column in ("revenue", "net_profit", "parent_net_profit", "ocf",
                              "total_assets", "total_equity", "roe_ttm")
        if column in visible.columns
    ]
    rows = []
    for _, row in visible.iterrows():
        for field in field_names:
            value = row.get(field)
            if pd.isna(value):
                continue
            rows.append({
                "trade_date": cutoff,
                "symbol": row["symbol"],
                "field": field,
                "value": float(value),
                "report_period": row.get("report_period"),
                "available_at": row.get("available_at"),
                "source": row.get("source"),
            })
    return pd.DataFrame(rows)
