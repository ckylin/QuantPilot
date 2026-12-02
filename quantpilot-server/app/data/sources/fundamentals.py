"""Financial statement source interface and factory (P2-1)."""

from __future__ import annotations

from typing import Protocol

import pandas as pd

from app.core.config import settings


class FinancialSource(Protocol):
    name: str

    def fetch_statements(self, symbol: str, start: str, end: str) -> pd.DataFrame: ...

    def fetch_daily_basic(self, symbol: str, start: str, end: str) -> pd.DataFrame: ...


def get_financial_source(name: str | None = None) -> FinancialSource:
    source = (name or settings.financial_source).lower()
    if source == "mock":
        from app.data.sources.adapters.mock import MockFinancialSource

        return MockFinancialSource()
    if source == "tushare":
        from app.data.sources.adapters.tushare import TushareFinancialSource

        return TushareFinancialSource(settings.tushare_token)
    if source == "akshare":
        from app.data.sources.adapters.akshare import AkshareFinancialSource

        return AkshareFinancialSource()
    raise ValueError(f"未知财报数据源: {source}")
