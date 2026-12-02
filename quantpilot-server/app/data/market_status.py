"""Market status (suspended / ST / board) from the L0 lake."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from app.data.lake import DEFAULT_LAKE_ROOT, read_partition


def load_status(lake_root: str | Path = DEFAULT_LAKE_ROOT,
                trade_date: Any | None = None) -> pd.DataFrame:
    """Load the latest status snapshot(s); empty DataFrame means 'unknown'."""
    return read_partition(lake_root, "status", trade_date=trade_date)


def _latest_status(status: pd.DataFrame, end: Any | None) -> pd.DataFrame:
    if status.empty or "trade_date" not in status.columns:
        return status
    frame = status.copy()
    if end is not None:
        cutoff = str(end)[:10]
        frame = frame[frame["trade_date"].astype(str) <= cutoff]
    if frame.empty:
        return frame
    latest = frame["trade_date"].astype(str).max()
    return frame[frame["trade_date"].astype(str) == latest]


def tradable_symbols(instruments: Any, lake_root: str | Path = DEFAULT_LAKE_ROOT,
                     trade_date: Any | None = None) -> Any:
    """Filter a symbol list by suspension status; unknown status = no filtering."""
    if isinstance(instruments, dict):
        # qlib 的 D.instruments('csi300') 可能返回配置 dict，原样保留。
        return instruments
    status = _latest_status(load_status(lake_root, trade_date), trade_date)
    if status.empty or "suspended" not in status.columns:
        return instruments
    allowed = set(
        status.loc[status["suspended"].astype(bool) == False, "symbol"].astype(str)
    )
    filtered = [symbol for symbol in instruments if str(symbol) in allowed]
    return filtered or instruments


def limit_threshold_for(symbol: str, is_st: bool = False,
                        board: str | None = None) -> float:
    """Conservative per-symbol price-limit ratio."""
    code = str(symbol).upper()
    if is_st:
        return 0.05
    board = (board or "").upper()
    if board == "BJ" or code.startswith("BJ"):
        return 0.30
    if board in {"CYB", "KC", "GEM", "STAR"} or code.startswith("SZ30") or code.startswith("SH688"):
        return 0.20
    return 0.10


def portfolio_limit_threshold(instruments: Any,
                              lake_root: str | Path = DEFAULT_LAKE_ROOT,
                              trade_date: Any | None = None,
                              default: float = 0.095) -> float:
    """qlib exchange_kwargs accepts one limit; use the tightest in the book."""
    if isinstance(instruments, dict):
        return default
    status = _latest_status(load_status(lake_root, trade_date), trade_date)
    if status.empty or "symbol" not in status.columns:
        return default
    by_symbol = {
        str(row["symbol"]): limit_threshold_for(
            str(row["symbol"]), bool(row.get("is_st", False)), row.get("board")
        )
        for _, row in status.iterrows()
    }
    limits = [by_symbol[str(symbol)] for symbol in instruments if str(symbol) in by_symbol]
    return min(limits) if limits else default
