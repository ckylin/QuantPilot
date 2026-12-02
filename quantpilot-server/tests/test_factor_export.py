"""P2-5 — L0 因子导出为 qlib binary 字段。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.data.export import export_factors_to_qlib, read_qlib_feature
from app.data.lake import write_partition
from app.data.snapshot import load_manifest


def _provider(tmp_path):
    provider = tmp_path / "cn_data"
    (provider / "calendars").mkdir(parents=True)
    (provider / "instruments").mkdir()
    (provider / "features" / "SH600000").mkdir(parents=True)
    (provider / "calendars" / "day.txt").write_text(
        "2024-01-02\n2024-01-03\n2024-01-04\n", encoding="utf-8"
    )
    (provider / "instruments" / "all.txt").write_text("SH600000\n", encoding="utf-8")
    original_close = np.array([10.0, 11.0, 12.0], dtype="<f4")
    (provider / "features" / "SH600000" / "close.day.bin").write_bytes(
        original_close.tobytes()
    )
    return provider, original_close


def test_export_factor_with_pit_forward_fill(tmp_path) -> None:
    provider, original_close = _provider(tmp_path)
    lake = tmp_path / "lake"

    write_partition(lake, "facts", "2024-01-02", pd.DataFrame([
        {"symbol": "SH600000", "field": "roe_ttm", "value": 0.10},
        {"symbol": "SH600000", "field": "close", "value": 999.0},
    ]))
    write_partition(lake, "facts", "2024-01-03", pd.DataFrame([
        {"symbol": "SH600000", "field": "roe_ttm", "value": 0.12},
    ]))

    result = export_factors_to_qlib(provider, lake_root=lake)

    assert result["written"] == 1
    assert "SH600000/roe_ttm" in result["items"]
    values = read_qlib_feature(provider, "SH600000", "roe_ttm")
    assert len(values) == 3
    assert np.isclose(values[0], 0.10) and np.isclose(values[1], 0.12)
    assert np.isclose(values[2], 0.12)  # 后续交易日 forward-fill

    close = read_qlib_feature(provider, "SH600000", "close")
    assert np.array_equal(close, original_close)  # 行情字段不被覆盖

    manifest = load_manifest(provider)
    assert "roe_ttm" in manifest["feature_fields"]
