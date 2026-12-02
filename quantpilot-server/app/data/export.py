"""P2-5 — export L0 factors into qlib binary feature fields."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.data.lake import DAILY_FIELDS, DEFAULT_LAKE_ROOT, read_partition
from app.data.snapshot import write_manifest

PROTECTED_FIELDS = set(DAILY_FIELDS) | {"change"}


def _calendar_dates(provider: Path) -> list[str]:
    path = provider / "calendars" / "day.txt"
    if not path.is_file():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
        if line.strip()
    ]


def _series_for_calendar(frame: pd.DataFrame, calendar: list[str]) -> np.ndarray:
    values = pd.to_numeric(frame["value"], errors="coerce")
    series = pd.Series(values.to_numpy(), index=pd.Index(frame["trade_date"], dtype=str))
    series = series[~series.index.duplicated(keep="last")]
    aligned = series.reindex(calendar).ffill()
    return aligned.to_numpy(dtype="<f4", na_value=np.nan)


def export_factors_to_qlib(
    provider_uri: str | Path,
    lake_root: str | Path = DEFAULT_LAKE_ROOT,
    fields: list[str] | None = None,
    symbols: list[str] | None = None,
    refresh_manifest: bool = True,
) -> dict[str, Any]:
    """Write `<field>.day.bin` files from the L0 facts panel.

    Values are PIT-safe: a factor appears only from its effective trade date
    onward and is forward-filled across later trading days.
    """
    provider = Path(provider_uri)
    calendar = _calendar_dates(provider)
    if not calendar:
        raise ValueError(f"qlib 交易日历为空: {provider / 'calendars' / 'day.txt'}")

    facts = read_partition(lake_root, "facts")
    if facts.empty:
        return {"written": 0, "reason": "L0 facts 为空", "fields": []}

    target_fields = [
        field for field in sorted(set(facts["field"].astype(str)))
        if field not in PROTECTED_FIELDS
        and (fields is None or field in fields)
    ]
    if symbols:
        facts = facts[facts["symbol"].isin(symbols)]

    written: list[str] = []
    for (symbol, field), group in facts.groupby(["symbol", "field"]):
        if field not in target_fields:
            continue
        directory = provider / "features" / str(symbol)
        directory.mkdir(parents=True, exist_ok=True)
        array = _series_for_calendar(group, calendar)
        (directory / f"{field}.day.bin").write_bytes(array.tobytes())
        written.append(f"{symbol}/{field}")

    if refresh_manifest and written:
        write_manifest(provider, source="factor_export")

    return {
        "written": len(written),
        "fields": target_fields,
        "symbols": sorted(set(str(s) for s in facts["symbol"].unique())),
        "items": written,
    }


def read_qlib_feature(provider_uri: str | Path, symbol: str,
                      field: str) -> np.ndarray:
    """Read a qlib float32 feature file (used by tests and diagnostics)."""
    path = Path(provider_uri) / "features" / symbol / f"{field}.day.bin"
    if not path.is_file():
        raise FileNotFoundError(path)
    return np.fromfile(path, dtype="<f4")
