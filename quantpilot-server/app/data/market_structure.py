"""P2-4 — point-in-time market structure history.

All records are append-only L0 events; queries replay events up to a trade
date, so backtests never see a constituent/ST/industry status from the future.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from app.data.lake import DEFAULT_LAKE_ROOT, read_partition, write_partition


def record_universe_changes(
    lake_root: str | Path,
    trade_date: Any,
    changes: Iterable[dict[str, Any]],
) -> int:
    """Append add/remove events for index membership."""
    rows = [
        {
            "trade_date": str(trade_date)[:10],
            "index": str(change["index"]),
            "symbol": str(change["symbol"]),
            "action": str(change["action"]),
            "source": change.get("source", "unknown"),
        }
        for change in changes
    ]
    if not rows:
        return 0
    write_partition(lake_root, "universe_membership", trade_date, pd.DataFrame(rows))
    return len(rows)


def record_symbol_status(
    lake_root: str | Path,
    trade_date: Any,
    rows: Iterable[dict[str, Any]],
) -> int:
    """Append ST / industry / listing-status snapshots."""
    data = [
        {
            "trade_date": str(trade_date)[:10],
            "symbol": str(row["symbol"]),
            "is_st": bool(row.get("is_st", False)),
            "industry": str(row.get("industry", "")),
            "listed": bool(row.get("listed", True)),
            "source": row.get("source", "unknown"),
        }
        for row in rows
    ]
    if not data:
        return 0
    write_partition(lake_root, "symbol_status", trade_date, pd.DataFrame(data))
    return len(data)


def universe_members_at(
    lake_root: str | Path, index: str, trade_date: Any
) -> set[str]:
    """Replay membership events up to ``trade_date``."""
    panel = read_partition(lake_root, "universe_membership")
    if panel.empty:
        return set()
    cutoff = str(trade_date)[:10]
    panel = panel[
        (panel["trade_date"].astype(str) <= cutoff)
        & (panel["index"].astype(str) == index)
    ].sort_values("trade_date")

    members: set[str] = set()
    for _, row in panel.iterrows():
        if row["action"] == "add":
            members.add(str(row["symbol"]))
        elif row["action"] == "remove":
            members.discard(str(row["symbol"]))
    return members


def symbol_status_at(
    lake_root: str | Path, trade_date: Any, symbol: str | None = None
) -> pd.DataFrame:
    """Latest status snapshot visible on ``trade_date``."""
    panel = read_partition(lake_root, "symbol_status")
    if panel.empty:
        return pd.DataFrame()
    cutoff = str(trade_date)[:10]
    panel = panel[panel["trade_date"].astype(str) <= cutoff].sort_values("trade_date")
    if symbol is not None:
        panel = panel[panel["symbol"].astype(str) == str(symbol)]
    if panel.empty:
        return pd.DataFrame()
    return panel.drop_duplicates("symbol", keep="last").reset_index(drop=True)


def is_st_at(lake_root: str | Path, trade_date: Any, symbol: str) -> bool:
    status = symbol_status_at(lake_root, trade_date, symbol)
    return bool(status.loc[0, "is_st"]) if not status.empty else False


def industry_at(lake_root: str | Path, trade_date: Any, symbol: str) -> str:
    status = symbol_status_at(lake_root, trade_date, symbol)
    return str(status.loc[0, "industry"]) if not status.empty else ""
