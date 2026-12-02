"""P2-6 — 真实 IC/IR 计算与准入。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.data.catalog import AssetCatalog
from app.data.evaluation import (
    compute_factor_metrics,
    metrics_from_lake,
    promote_factor,
)
from app.data.seed import seed_catalog
from app.data.service import DataService


def _panels():
    rng = np.random.default_rng(7)
    dates = pd.date_range("2023-01-02", periods=20, freq="B")
    symbols = [f"SH60000{i}" for i in range(10)]
    factor_values = rng.normal(size=(20, 10))
    returns = factor_values * 0.01 + rng.normal(scale=0.005, size=(20, 10))
    factor = pd.DataFrame(factor_values, index=dates, columns=symbols)
    ret = pd.DataFrame(returns, index=dates, columns=symbols)
    return factor, ret


def test_compute_factor_metrics() -> None:
    factor, ret = _panels()
    metrics = compute_factor_metrics(factor, ret, evaluated_on="test")

    assert metrics["ic_mean"] > 0.5
    assert metrics["ir"] > 1.0
    assert metrics["rank_ic_mean"] == metrics["ic_mean"]
    assert metrics["turnover"] >= 0
    assert metrics["evaluated_on"] == "test"


def test_metrics_from_lake_panel() -> None:
    factor, ret = _panels()
    facts = factor.stack().rename("value").reset_index()
    facts.columns = ["trade_date", "symbol", "value"]
    facts["field"] = "roe_ttm"

    metrics = metrics_from_lake(facts, ret, "roe_ttm")
    assert metrics["ic_mean"] > 0.5


def test_promotion_gate() -> None:
    catalog = AssetCatalog()
    seed_catalog(DataService(catalog=catalog))

    passed, performance = promote_factor(
        catalog, "factor:momentum_20d",
        {"ic_mean": 0.05, "ic_std": 0.05, "ir": 1.0, "evaluated_on": "test"},
    )
    assert passed is True
    assert catalog.require("factor:momentum_20d").status == "active"
    assert performance.ic_mean == 0.05

    passed, _ = promote_factor(
        catalog, "factor:volume_ratio",
        {"ic_mean": 0.001, "ic_std": 0.05, "ir": 0.02, "evaluated_on": "test"},
    )
    assert passed is False
    assert catalog.require("factor:volume_ratio").status == "deprecated"
