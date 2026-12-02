"""W6 — L0 Parquet 只追加分区写入。"""

from __future__ import annotations

import pandas as pd
import pytest

from app.data.lake import (
    partition_dir,
    read_partition,
    write_partition,
)


def _frame(close: float) -> pd.DataFrame:
    return pd.DataFrame({
        "symbol": ["SH600000"],
        "close": [close],
        "volume": [1000],
    })


def test_write_and_read_latest_version(tmp_path) -> None:
    root = tmp_path / "lake"
    first = write_partition(root, "daily", "2024-01-02", _frame(10.0))
    second = write_partition(root, "daily", "2024-01-02", _frame(11.0))

    assert first.name == "v0001.parquet"
    assert second.name == "v0002.parquet"
    assert first.exists() and second.exists()

    latest = read_partition(root, "daily", "2024-01-02")
    assert latest["close"].tolist() == [11.0]


def test_same_version_never_overwritten(tmp_path) -> None:
    root = tmp_path / "lake"
    write_partition(root, "daily", "2024-01-02", _frame(10.0), version="v0001")
    with pytest.raises(FileExistsError):
        write_partition(root, "daily", "2024-01-02", _frame(99.0), version="v0001")


def test_read_all_partitions(tmp_path) -> None:
    root = tmp_path / "lake"
    write_partition(root, "daily", "2024-01-02", _frame(10.0))
    write_partition(root, "daily", "2024-01-03", _frame(11.0))

    all_data = read_partition(root, "daily")
    assert sorted(all_data["trade_date"].tolist()) == ["2024-01-02", "2024-01-03"]
    assert partition_dir(root, "daily", "2024-01-02").is_dir()


def test_empty_partition_rejected(tmp_path) -> None:
    with pytest.raises(ValueError):
        write_partition(tmp_path / "lake", "daily", "2024-01-02", pd.DataFrame())
