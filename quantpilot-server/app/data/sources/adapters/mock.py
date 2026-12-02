"""Deterministic mock financial statements for offline tests."""

from __future__ import annotations

import pandas as pd

from app.data.normalize import normalize_symbol

_PERIODS = [
    ("2022-12-31", "2023-03-30", 1.00, 10.0e9),
    ("2023-03-31", "2023-04-28", 0.25, 2.5e9),
    ("2023-06-30", "2023-08-30", 0.50, 5.2e9),
    ("2023-09-30", "2023-10-30", 0.75, 8.1e9),
    ("2023-12-31", "2024-03-28", 1.00, 11.0e9),
    ("2024-03-31", "2024-04-29", 0.25, 2.8e9),
]


class MockFinancialSource:
    name = "mock"

    def fetch_statements(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        symbol = normalize_symbol(symbol)
        scale = 1.0 if symbol == "SH600000" else 0.8
        rows = []
        for period, ann_date, fraction, annual_revenue in _PERIODS:
            revenue = annual_revenue * fraction * scale
            rows.append({
                "symbol": symbol,
                "report_period": period,
                "report_type": "1",
                "ann_date": ann_date,
                "f_ann_date": ann_date,
                "update_flag": "1",
                "currency": "CNY",
                "source": "mock",
                "source_row_id": f"mock:{symbol}:{period}:{ann_date}",
                "revenue": revenue,
                "op_cost": revenue * 0.60,
                "net_profit": revenue * 0.10,
                "parent_net_profit": revenue * 0.09,
                "ocf": revenue * 0.12,
                "total_assets": 20.0e9 * scale,
                "total_liab": 8.0e9 * scale,
                "total_equity": 12.0e9 * scale,
                "total_shares": 1.0e9 * scale,
            })
        frame = pd.DataFrame(rows)
        avail = pd.to_datetime(frame["f_ann_date"])
        return frame[(avail >= str(start)) & (avail <= str(end))].reset_index(drop=True)

    def fetch_daily_basic(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        return pd.DataFrame(columns=["trade_date", "symbol", "pe_ttm", "pb", "ps_ttm"])
