"""W1 — 数据快照 manifest 与新鲜度判定。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from app.data.snapshot import (
    assert_fresh,
    build_manifest,
    load_manifest,
    write_manifest,
)


def test_build_manifest_from_minimal_qlib_dir(tmp_data_dir: Path) -> None:
    manifest = build_manifest(tmp_data_dir, source="test")

    assert manifest["schema_version"] == "1.0"
    assert manifest["last_trade_date"] == "2024-01-03"
    assert manifest["calendar_start"] == "2024-01-02"
    assert manifest["instrument_count"] == 1
    assert set(manifest["feature_fields"]) >= {
        "open", "high", "low", "close", "volume", "amount", "vwap", "adjclose", "factor"
    }
    assert manifest["file_count"] >= 3
    assert manifest["snapshot_id"].startswith("2024-01-03-")
    assert len(manifest["checksum"]) == 64


def test_write_and_load_manifest(tmp_data_dir: Path) -> None:
    path = write_manifest(tmp_data_dir, source="test")
    assert path.is_file()

    loaded = load_manifest(tmp_data_dir)
    assert loaded["source"] == "test"
    assert loaded["snapshot_id"] == build_manifest(tmp_data_dir)["snapshot_id"]


def test_assert_fresh_thresholds(tmp_data_dir: Path) -> None:
    write_manifest(tmp_data_dir, source="test")
    manifest = load_manifest(tmp_data_dir)

    fresh = assert_fresh(manifest, today=date(2024, 1, 4), warn_days=1, block_days=3)
    assert fresh["freshness"] == "fresh"
    assert fresh["lag_trading_days"] == 1

    warn = assert_fresh(manifest, today=date(2024, 1, 8), warn_days=1, block_days=3)
    assert warn["freshness"] == "warn"
    assert warn["lag_trading_days"] == 3

    stale = assert_fresh(manifest, today=date(2024, 1, 15), warn_days=1, block_days=3)
    assert stale["freshness"] == "stale"
    assert stale["lag_trading_days"] > 3


def test_build_manifest_requires_calendar(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError):
        build_manifest(empty)
