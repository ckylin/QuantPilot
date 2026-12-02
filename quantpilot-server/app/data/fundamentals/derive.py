"""Derive TTM and quality factors from cumulative financial statements."""

from __future__ import annotations

import math

import pandas as pd

FLOW_FIELDS = ("revenue", "op_cost", "net_profit", "parent_net_profit", "ocf")
STOCK_FIELDS = ("total_assets", "total_liab", "total_equity", "total_shares")

DERIVED_FACTORS = (
    "roe_ttm", "revenue_yoy", "net_profit_yoy", "ocf_to_net_profit",
    "gross_margin", "debt_to_assets",
)


def _safe_div(numerator, denominator):
    if numerator is None or denominator is None:
        return None
    if pd.isna(numerator) or pd.isna(denominator) or float(denominator) == 0:
        return None
    return float(numerator) / float(denominator)


def derive_metrics(filings: pd.DataFrame) -> pd.DataFrame:
    """Return long-format PIT facts: trade_date, symbol, field, value, ..."""
    if filings.empty:
        return pd.DataFrame(columns=[
            "trade_date", "symbol", "field", "value", "report_period", "available_at"
        ])

    frame = filings.copy()
    frame["_period_dt"] = pd.to_datetime(frame["report_period"], errors="coerce")
    frame = frame.dropna(subset=["_period_dt"])
    frame["_year"] = frame["_period_dt"].dt.year
    frame["_quarter"] = frame["_period_dt"].dt.quarter

    rows: list[dict] = []
    for symbol, group in frame.groupby("symbol"):
        group = group.sort_values("_period_dt").reset_index(drop=True)

        for field in FLOW_FIELDS:
            singles: list[float | None] = []
            previous_by_year: dict[int, float] = {}
            for _, row in group.iterrows():
                cumulative = row.get(field)
                if group.at[row.name, "_quarter"] == 1:
                    single = cumulative
                else:
                    previous = previous_by_year.get(int(row["_year"]))
                    single = (
                        float(cumulative) - float(previous)
                        if pd.notna(cumulative) and previous is not None
                        else None
                    )
                singles.append(single)
                if pd.notna(cumulative):
                    previous_by_year[int(row["_year"])] = float(cumulative)
            group[field + "_ttm"] = pd.Series(singles).rolling(4, min_periods=4).sum()

        for position, row in group.iterrows():
            meta = {
                "trade_date": row.get("effective_trade_date"),
                "symbol": symbol,
                "report_period": row.get("report_period"),
                "available_at": row.get("available_at"),
                "source": row.get("source", "unknown"),
            }

            def add(field: str, value) -> None:
                if value is None or (isinstance(value, float) and math.isnan(value)):
                    return
                rows.append({**meta, "field": field, "value": float(value)})

            for field in (*FLOW_FIELDS, *STOCK_FIELDS):
                if field in row:
                    add(field + "_latest", row[field])

            revenue_ttm = row.get("revenue_ttm")
            profit_ttm = row.get("parent_net_profit_ttm")
            cost_ttm = row.get("op_cost_ttm")
            ocf_ttm = row.get("ocf_ttm")
            equity = row.get("total_equity")
            assets = row.get("total_assets")
            liab = row.get("total_liab")

            add("roe_ttm", _safe_div(profit_ttm, equity))
            add("gross_margin", _safe_div(
                float(revenue_ttm) - float(cost_ttm) if pd.notna(revenue_ttm) and pd.notna(cost_ttm) else None,
                revenue_ttm,
            ))
            add("ocf_to_net_profit", _safe_div(ocf_ttm, abs(float(profit_ttm)) if pd.notna(profit_ttm) else None))
            add("debt_to_assets", _safe_div(liab, assets))
            if position >= 4:
                add("revenue_yoy", _safe_div(
                    float(revenue_ttm) - float(group.at[position - 4, "revenue_ttm"]),
                    group.at[position - 4, "revenue_ttm"],
                ))
                add("net_profit_yoy", _safe_div(
                    float(profit_ttm) - float(group.at[position - 4, "parent_net_profit_ttm"]),
                    group.at[position - 4, "parent_net_profit_ttm"],
                ))

    return pd.DataFrame(rows)
