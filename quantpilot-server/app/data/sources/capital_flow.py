"""P2-2 — capital flow source interface and mock adapter."""

from __future__ import annotations

from typing import Protocol

import pandas as pd


class CapitalFlowSource(Protocol):
    name: str

    def fetch(self, symbol: str, start: str, end: str) -> pd.DataFrame: ...


class MockCapitalFlowSource:
    name = "mock_capital_flow"

    def fetch(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        dates = pd.bdate_range(start, end)
        if len(dates) == 0:
            return pd.DataFrame()
        seed = sum(ord(char) for char in symbol)
        rng = pd.Series(range(len(dates)), index=dates)
        return pd.DataFrame({
            "trade_date": dates.strftime("%Y-%m-%d"),
            "symbol": symbol,
            "north_net": ((rng + seed) % 11 - 5) * 1.0e7,
            "main_net": ((rng * 3 + seed) % 13 - 6) * 5.0e6,
            "margin_balance": 1.0e8 + ((rng + seed) % 7) * 1.0e6,
            "source": "mock",
        }).reset_index(drop=True)


class AkshareCapitalFlowSource:
    name = "akshare_capital_flow"

    def fetch(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        import akshare as ak

        code = symbol[2:]
        # akshare>=1.20.45 将 stock_individual_fund_flow 更名为
        # stock_fund_flow_individual_hist_em；兼容新旧两种版本。
        fetch_fn = getattr(
            ak, "stock_fund_flow_individual_hist_em", None
        ) or getattr(ak, "stock_individual_fund_flow", None)
        if fetch_fn is None:
            raise RuntimeError("当前 akshare 版本没有个股资金流历史接口")

        frame = fetch_fn(symbol=code, market=symbol[:2].lower())
        frame = frame.rename(columns={"日期": "trade_date", "主力净流入-净额": "main_net"})
        if "main_net" not in frame.columns:
            raise ValueError(f"{symbol} 资金流接口缺少主力净流入字段: {list(frame.columns)}")
        frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.strftime("%Y-%m-%d")
        frame["symbol"] = symbol
        # 东方财富个股资金流不提供北向个股净流入与融资余额，保持空值，
        # 由 L0 facts 按字段过滤，绝不编造。
        frame["north_net"] = None
        frame["margin_balance"] = None
        frame["source"] = "akshare"
        return frame[
            (frame["trade_date"] >= str(start)[:10])
            & (frame["trade_date"] <= str(end)[:10])
        ].reset_index(drop=True)


def get_capital_flow_source(name: str = "mock") -> CapitalFlowSource:
    if name == "mock":
        return MockCapitalFlowSource()
    if name == "akshare":
        return AkshareCapitalFlowSource()
    raise ValueError(f"未知资金流数据源: {name}")
