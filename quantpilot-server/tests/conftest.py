"""Shared test fixtures."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Make ``app`` importable when pytest is launched from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 测试永远不碰真实数据库。默认配置已经是 SQLite 文件（.cache/quantpilot.db），
# 若沿用它，用例之间会共享脏数据、并在仓库里留下文件。这里在 import app 之前
# 显式关闭 SQL 存储（"none" = 内存仓储），需要库的用例自己调
# configure_database("sqlite://") 指定内存库。
os.environ["QP_DATABASE_URL"] = "none"

# 测试也不读开发机的真实行情目录：默认引擎必须是"不可用"，否则同一份用例
# 在装了数据的机器上会走出完全不同的分支。
os.environ["QP_QLIB_PROVIDER_URI"] = str(
    Path(__file__).resolve().parent / "__no_such_qlib_data__"
)

BASE_SPEC = {
    "spec_version": "0.1",
    "meta": {
        "name": "沪深300动量Top20月度调仓",
        "intent": "沪深300里动量最强的20只股票，每月调仓",
        "tags": ["momentum"],
    },
    "universe": {"type": "builtin", "name": "csi300"},
    "date_range": {"start": "2020-01-01", "end": "2024-12-31"},
    "rebalance": {"freq": "month"},
    "signal": {
        "type": "expression",
        "expression": "$close / Ref($close, 20) - 1",
        "direction": "desc",
    },
    "portfolio": {"selection": "topk", "topk": 20, "weighting": "equal"},
    "benchmark": "csi300",
}


@pytest.fixture
def base_spec() -> dict:
    """A fresh copy of the baseline Spec dict on every test."""
    import copy

    return copy.deepcopy(BASE_SPEC)


@pytest.fixture
def tmp_data_dir(tmp_path: Path) -> Path:
    """最小 qlib 风格数据目录，供 W1/W2 等非真实数据测试复用。

    不触碰仓库里的 sandbox/data，也不依赖真实行情文件。
    """
    import struct

    data_dir = tmp_path / "cn_data"
    (data_dir / "calendars").mkdir(parents=True)
    (data_dir / "instruments").mkdir()
    (data_dir / "features" / "SH600000").mkdir(parents=True)
    (data_dir / "calendars" / "day.txt").write_text(
        "2024-01-02\n2024-01-03\n", encoding="utf-8"
    )
    (data_dir / "instruments" / "all.txt").write_text("SH600000\n", encoding="utf-8")
    for field in ("open", "high", "low", "close", "volume", "amount",
                  "vwap", "adjclose", "factor"):
        (data_dir / "features" / "SH600000" / f"{field}.day.bin").write_bytes(
            struct.pack("<ff", 10.0, 10.5)
        )
    return data_dir
