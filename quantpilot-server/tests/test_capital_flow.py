"""P2-2 — 资金流 L0 分区、facts 长表与因子登记。"""

from __future__ import annotations

import pandas as pd

from app.data.catalog import AssetCatalog
from app.data.evaluation import metrics_from_lake
from app.data.export import export_factors_to_qlib, read_qlib_feature
from app.data.jobs.capital_flow_daily import run_capital_flow_update
from app.data.lake import read_partition, write_partition
from app.data.seed import seed_catalog
from app.data.service import DataService
from app.data.sources.capital_flow import MockCapitalFlowSource

SYMBOLS = ["SH600000", "SH600001", "SH600002", "SH600003", "SH600004"]


def test_capital_flow_job_writes_partitions(tmp_path) -> None:
    result = run_capital_flow_update(
        tmp_path / "lake",
        symbols=["SH600000"],
        start="2024-01-01",
        end="2024-01-05",
        source=MockCapitalFlowSource(),
    )

    assert result["success"] is True, result
    panel = read_partition(tmp_path / "lake", "capital_flow")
    assert not panel.empty
    assert {"north_net", "main_net", "margin_balance"} <= set(panel.columns)
    assert set(panel["symbol"]) == {"SH600000"}


def test_capital_flow_job_writes_facts_for_downstream(tmp_path) -> None:
    lake = tmp_path / "lake"
    result = run_capital_flow_update(
        lake, symbols=SYMBOLS[:2], start="2024-01-01", end="2024-01-05",
        source=MockCapitalFlowSource(),
    )

    assert result["success"] is True, result
    assert result["fact_rows"] > 0
    facts = read_partition(lake, "facts")
    assert {"symbol", "field", "value", "available_at"} <= set(facts.columns)
    assert set(facts["field"]) == {"north_net", "main_net", "margin_balance"}
    assert facts["available_at"].notna().all()


def test_capital_flow_facts_do_not_overwrite_other_fields(tmp_path) -> None:
    lake = tmp_path / "lake"
    write_partition(lake, "facts", "2024-01-02", pd.DataFrame([{
        "symbol": "SH600000", "field": "roe_ttm", "value": 0.12,
        "available_at": "2024-01-02", "source": "mock",
    }]))

    result = run_capital_flow_update(
        lake, symbols=["SH600000"], start="2024-01-01", end="2024-01-05",
        source=MockCapitalFlowSource(),
    )
    assert result["success"] is True, result
    facts_day = read_partition(lake, "facts", "2024-01-02")
    assert "roe_ttm" in set(facts_day["field"])
    assert {"north_net", "main_net", "margin_balance"} <= set(facts_day["field"])


def test_capital_flow_factor_exports_and_evaluates(tmp_path) -> None:
    lake = tmp_path / "lake"
    provider = tmp_path / "provider"
    (provider / "calendars").mkdir(parents=True)
    dates = pd.bdate_range("2024-01-01", "2024-01-31").strftime("%Y-%m-%d")
    (provider / "calendars" / "day.txt").write_text("\n".join(dates) + "\n", encoding="utf-8")

    job = run_capital_flow_update(
        lake, symbols=SYMBOLS, start="2024-01-01", end="2024-01-31",
        source=MockCapitalFlowSource(),
    )
    assert job["success"] is True, job

    exported = export_factors_to_qlib(
        provider, lake_root=lake,
        fields=["north_net", "main_net", "margin_balance"],
        refresh_manifest=False,
    )
    assert exported["written"] == len(SYMBOLS) * 3
    values = read_qlib_feature(provider, "SH600000", "north_net")
    assert len(values) == len(dates)
    assert pd.Series(values).notna().any()

    facts = read_partition(lake, "facts")
    north_panel = facts[facts["field"] == "north_net"].pivot_table(
        index="trade_date", columns="symbol", values="value", aggfunc="last"
    )
    # 用因子本身构造可预测的收益面板，验证评估链路确实产出指标；
    # 这不代表真实策略绩效。
    metrics = metrics_from_lake(facts, north_panel, "north_net")
    assert metrics["ic_mean"] > 0.9
    assert metrics["evaluated_on"] == "l0_facts"


def test_capital_flow_factors_registered() -> None:
    catalog = AssetCatalog()
    seed_catalog(DataService(catalog=catalog))

    source = catalog.require("ds:capital_flow_cn")
    assert source.point_in_time is True
    assert source.available_date_field == "trade_date"

    factor = catalog.require("factor:north_net")
    assert factor.kind == "TABLE_COL"
    assert factor.table_ref == "ds:capital_flow_cn"
