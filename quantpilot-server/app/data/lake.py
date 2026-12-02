"""L0 data lake — append-only Parquet partitions.

The qlib binary directory is a derived artifact (L1). The lake is the source of
truth: a partition is never overwritten, and a new ingest produces a new
version file under the same ``trade_date`` partition.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from app.core.config import PROJECT_ROOT

DEFAULT_LAKE_ROOT = Path(PROJECT_ROOT) / "data" / "lake"

DAILY_FIELDS = (
    "open", "high", "low", "close", "volume", "amount",
    "vwap", "adjclose", "factor",
)


def normalize_trade_date(value: Any) -> str:
    """Return a canonical YYYY-MM-DD trade date string."""
    text = str(value)[:10]
    return date.fromisoformat(text).isoformat()


def partition_dir(root: str | Path, dataset: str, trade_date: Any) -> Path:
    return Path(root) / dataset / f"trade_date={normalize_trade_date(trade_date)}"


def _next_version(directory: Path) -> str:
    if not directory.is_dir():
        return "v0001"
    versions = [
        int(p.stem[1:])
        for p in directory.glob("v*.parquet")
        if p.stem.startswith("v") and p.stem[1:].isdigit()
    ]
    return f"v{max(versions, default=0) + 1:04d}"


def write_partition(root: str | Path, dataset: str, trade_date: Any,
                    df: pd.DataFrame, version: str | None = None) -> Path:
    """Append a new Parquet file to a trade_date partition; never overwrite."""
    if df.empty:
        raise ValueError("拒绝写入空分区")
    directory = partition_dir(root, dataset, trade_date)
    directory.mkdir(parents=True, exist_ok=True)
    version = version or _next_version(directory)
    path = directory / f"{version}.parquet"
    if path.exists():
        raise FileExistsError(f"分区版本已存在，禁止覆盖: {path}")
    df.to_parquet(path, index=False)
    return path


def _latest_file(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    files = sorted(directory.glob("*.parquet"))
    return files[-1] if files else None


def read_partition(root: str | Path, dataset: str,
                   trade_date: Any | None = None) -> pd.DataFrame:
    """Read the latest version of one partition, or all partitions."""
    base = Path(root) / dataset
    if trade_date is not None:
        path = _latest_file(partition_dir(root, dataset, trade_date))
        return pd.read_parquet(path) if path else pd.DataFrame()

    if not base.is_dir():
        return pd.DataFrame()
    frames: list[pd.DataFrame] = []
    for directory in sorted(p for p in base.iterdir() if p.name.startswith("trade_date=")):
        path = _latest_file(directory)
        if path is None:
            continue
        frame = pd.read_parquet(path)
        frame["trade_date"] = directory.name.split("=", 1)[1]
        frames.append(frame)
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def merge_facts_partition(root: str | Path, trade_date: Any,
                          facts: pd.DataFrame,
                          keys: tuple[str, ...] = ("symbol", "field")) -> Path:
    """Refresh selected fact rows in one partition without dropping other fields.

    Different ingest jobs (financials, capital flow, sentiment ...) all write
    long-format facts. A plain ``write_partition`` would replace the whole
    trade_date slice; this helper keeps rows whose keys are not being refreshed
    and appends a new immutable version.
    """
    if facts.empty:
        raise ValueError("拒绝写入空 facts 分区")
    missing = set(keys) - set(facts.columns)
    if missing:
        raise ValueError(f"facts 缺少键字段: {sorted(missing)}")

    existing = read_partition(root, "facts", trade_date)
    if not existing.empty and set(keys) <= set(existing.columns):
        old_keys = pd.MultiIndex.from_frame(existing[list(keys)])
        new_keys = pd.MultiIndex.from_frame(facts[list(keys)])
        existing = existing[~old_keys.isin(new_keys)]

    merged = pd.concat([existing, facts], ignore_index=True)
    return write_partition(root, "facts", trade_date, merged)


def bootstrap_from_qlib(provider_uri: str | Path, lake_root: str | Path = DEFAULT_LAKE_ROOT,
                        start: str = "2000-01-01", end: str | None = None,
                        symbols: list[str] | None = None) -> int:
    """One-time backfill from an existing qlib bin directory into L0.

    qlib is imported lazily so tests and API workers do not need it installed.
    Returns the number of trade_date partitions written.
    """
    import qlib
    from qlib.constant import REG_CN
    from qlib.data import D

    end = end or date.today().isoformat()
    qlib.init(provider_uri=str(provider_uri), region=REG_CN)
    universe = symbols or D.instruments("all")
    fields = [f"${field}" for field in DAILY_FIELDS]

    raw = D.features(universe, fields, start, end, freq="day").reset_index()
    raw = raw.rename(columns={column: column.lstrip("$") for column in raw.columns})
    if "datetime" in raw.columns:
        raw = raw.rename(columns={"datetime": "trade_date"})
    raw["trade_date"] = pd.to_datetime(raw["trade_date"]).dt.strftime("%Y-%m-%d")

    daily = raw.copy()
    status = pd.DataFrame({
        "trade_date": raw["trade_date"],
        "symbol": raw["instrument"],
        "suspended": raw["volume"].fillna(0) <= 0,
        "board": raw["instrument"].str[:3].map(
            lambda prefix: "SH" if prefix == "SH6" else "SZ"
        ),
        "is_st": False,
        "source": "qlib_bin_bootstrap",
    })

    written = 0
    for trade_date, frame in daily.groupby("trade_date"):
        write_partition(lake_root, "daily", trade_date,
                        frame.drop(columns=["instrument"], errors="ignore"))
        status_frame = status[status["trade_date"] == trade_date].drop(
            columns=["trade_date"]
        )
        write_partition(lake_root, "status", trade_date, status_frame)
        written += 1
    return written
