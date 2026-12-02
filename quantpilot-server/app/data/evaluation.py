"""P2-6 — real factor evaluation and promotion gates."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from app.data.catalog import AssetCatalog
from app.data.schemas import FactorPerformance

TRADING_DAYS = 252


def compute_factor_metrics(factor: pd.DataFrame,
                           forward_return: pd.DataFrame,
                           evaluated_on: str = "custom") -> dict[str, Any]:
    """Cross-sectional rank IC metrics from aligned wide panels.

    Both inputs are DataFrames indexed by trade_date with symbols as columns.
    """
    common_dates = factor.index.intersection(forward_return.index)
    factor = factor.loc[common_dates]
    forward_return = forward_return.loc[common_dates]

    ic_values: list[float] = []
    for trade_date in common_dates:
        row_factor = factor.loc[trade_date].dropna()
        row_return = forward_return.loc[trade_date].reindex(row_factor.index).dropna()
        aligned = row_factor.reindex(row_return.index)
        if len(aligned) < 5 or aligned.nunique() < 2:
            continue
        # rank + Pearson == Spearman，避免引入 scipy 依赖。
        corr = aligned.rank().corr(row_return.rank())
        if pd.notna(corr):
            ic_values.append(float(corr))

    series = pd.Series(ic_values, dtype=float)
    ic_mean = float(series.mean()) if len(series) else 0.0
    ic_std = float(series.std()) if len(series) > 1 else 0.0
    ir = ic_mean / ic_std if ic_std else 0.0

    ranks = factor.rank(axis=1)
    turnover = float(ranks.diff().abs().mean().mean()) if len(ranks) > 1 else 0.0

    long_short: list[float] = []
    for trade_date in common_dates:
        row_factor = factor.loc[trade_date].dropna()
        row_return = forward_return.loc[trade_date].reindex(row_factor.index).dropna()
        aligned = row_factor.reindex(row_return.index)
        if len(aligned) < 10:
            continue
        cutoff = max(1, len(aligned) // 5)
        top = aligned.nlargest(cutoff).index
        bottom = aligned.nsmallest(cutoff).index
        long_short.append(
            float(row_return.loc[top].mean() - row_return.loc[bottom].mean())
        )
    ls_mean = float(np.mean(long_short)) if long_short else 0.0

    return {
        "ic_mean": ic_mean,
        "ic_std": ic_std,
        "ir": ir,
        "rank_ic_mean": ic_mean,
        "turnover": turnover,
        "long_short_return": ls_mean * TRADING_DAYS,
        "decay": {"d1": ic_mean},
        "evaluated_on": evaluated_on,
        "evaluated_at": datetime.now(),
    }


def metrics_from_lake(facts: pd.DataFrame,
                      forward_return: pd.DataFrame,
                      field: str,
                      evaluated_on: str = "l0_facts") -> dict[str, Any]:
    """Pivot a long-format facts panel and evaluate one factor."""
    subset = facts[facts["field"] == field]
    if subset.empty:
        raise ValueError(f"L0 facts 中没有因子: {field}")
    panel = subset.pivot_table(
        index="trade_date", columns="symbol", values="value", aggfunc="last"
    )
    return compute_factor_metrics(panel, forward_return, evaluated_on=evaluated_on)


def promote_factor(catalog: AssetCatalog, factor_id: str,
                   metrics: dict[str, Any],
                   min_ic: float = 0.02,
                   min_ir: float = 0.30) -> tuple[bool, FactorPerformance]:
    """Write real performance and gate the factor status."""
    factor = catalog.require(factor_id)
    performance = FactorPerformance.model_validate(metrics)
    passed = (
        performance.ic_mean is not None
        and performance.ic_mean >= min_ic
        and performance.ir is not None
        and performance.ir >= min_ir
    )
    updated = factor.model_copy(update={
        "performance": performance,
        "status": "active" if passed else "deprecated",
    })
    catalog.register(updated)
    return passed, performance
