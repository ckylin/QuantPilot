"""观察期本地 qlib 引擎：直接读二进制行情 + 表达式打分。"""

from __future__ import annotations

import struct
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from app.tracking.engine import EngineUnavailable
from app.tracking.qlib_engine import QlibLocalEngine

DAYS = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06"]


def write_bin(path: Path, values: list[float], start: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.write(struct.pack("<f", float(start)))
        handle.write(np.asarray(values, dtype="<f4").tobytes())


@pytest.fixture()
def qlib_dir(tmp_path: Path) -> Path:
    root = tmp_path / "cn_data"
    (root / "calendars").mkdir(parents=True)
    (root / "calendars" / "day.txt").write_text("\n".join(DAYS) + "\n", encoding="utf-8")
    (root / "instruments").mkdir()
    (root / "instruments" / "csi300.txt").write_text(
        "SH600000\t2000-01-01\t2026-12-31\n"
        "SZ000001\t2000-01-01\t2026-12-31\n"
        "SH600001\t2000-01-01\t2026-12-31\n",
        encoding="utf-8",
    )
    closes = {
        "SH600000": [10.0, 10.5, 11.0, 11.2, 11.5],
        "SZ000001": [20.0, 20.2, 20.4, 20.3, 20.1],
        "SH600001": [5.0, 4.9, 4.8, 4.7, 4.6],
        "SH000300": [100.0, 101.0, 102.0, 103.0, 104.0],
    }
    volumes = {
        "SH600000": [1000, 1000, 1000, 1000, 1000],
        "SZ000001": [1000, 1000, 1000, 1000, 1000],
        "SH600001": [1000, 0, 1000, 1000, 1000],
        "SH000300": [1000, 1000, 1000, 1000, 1000],
    }
    for symbol, series in closes.items():
        write_bin(root / "features" / symbol / "close.day.bin", series)
        write_bin(root / "features" / symbol / "open.day.bin", series)
        write_bin(root / "features" / symbol / "volume.day.bin", volumes[symbol])
    (root / "manifest.json").write_text(
        '{"snapshot_id":"snap-test","last_trade_date":"2026-11-06",'
        '"checksum":"x","schema_version":"1.0"}',
        encoding="utf-8",
    )
    return root


SPEC = {
    "spec_version": "0.1",
    "meta": {"name": "引擎测试", "intent": "测试", "tags": ["momentum"]},
    "universe": {"type": "builtin", "name": "csi300"},
    "date_range": {"start": "2026-11-02", "end": "2026-11-06"},
    "rebalance": {"freq": "day"},
    "signal": {"type": "expression", "expression": "$close / Ref($close, 1) - 1",
               "direction": "desc"},
    "portfolio": {"selection": "topk", "topk": 1, "weighting": "equal"},
    "benchmark": "csi300",
}


def test_load_day_bars_and_benchmark(qlib_dir: Path) -> None:
    engine = QlibLocalEngine(qlib_dir)
    ctx = engine.load_day(
        {"shares": {"SH600000": 100}, "pending_targets": [{"symbol": "SZ000001"}]},
        date(2026, 11, 4),
    )
    assert ctx.data_snapshot_id == "snap-test"
    assert ctx.bench_close == pytest.approx(102.0)
    assert ctx.bars["SH600000"].close == pytest.approx(11.0)
    assert ctx.bars["SH600000"].prev_close == pytest.approx(10.5)
    assert ctx.bars["SH600000"].suspended is False
    assert ctx.bars["SZ000001"].open == pytest.approx(20.4)


def test_suspended_flag_from_volume(qlib_dir: Path) -> None:
    engine = QlibLocalEngine(qlib_dir)
    ctx = engine.load_day({"shares": {"SH600001": 100}}, date(2026, 11, 3))
    assert ctx.bars["SH600001"].suspended is True
    assert ctx.bars["SH600001"].close == pytest.approx(4.9)


def test_score_expression_picks_highest_momentum(qlib_dir: Path) -> None:
    engine = QlibLocalEngine(qlib_dir)
    ctx = engine.load_day({}, date(2026, 11, 4))
    scores = engine.score({"spec": SPEC}, ctx)
    # 11-03 -> 11-04: SH600000 +4.76% > SZ000001 +0.99% > SH600001 -2.04%
    assert max(scores, key=scores.get) == "SH600000"
    assert scores["SH600001"] < 0


def test_score_filters_union(qlib_dir: Path) -> None:
    engine = QlibLocalEngine(qlib_dir)
    ctx = engine.load_day({}, date(2026, 11, 4))
    spec = dict(SPEC)
    spec["filters"] = [{"field": "$close", "op": "gt", "value": 10.0}]
    scores = engine.score({"spec": spec}, ctx)
    assert set(scores) == {"SH600000", "SZ000001"}


def test_non_trading_day_is_explicit_error(qlib_dir: Path) -> None:
    engine = QlibLocalEngine(qlib_dir)
    with pytest.raises(EngineUnavailable) as exc:
        engine.load_day({}, date(2026, 11, 7))
    assert "交易日" in str(exc.value)


def test_model_signal_is_explicitly_unsupported(qlib_dir: Path) -> None:
    engine = QlibLocalEngine(qlib_dir)
    ctx = engine.load_day({}, date(2026, 11, 4))
    spec = dict(SPEC)
    spec["signal"] = {"type": "model", "model": {"type": "lgbm"}}
    with pytest.raises(EngineUnavailable) as exc:
        engine.score({"spec": spec}, ctx)
    assert "模型" in str(exc.value)
