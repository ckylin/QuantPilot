"""W11 — 财报 PIT、TTM 派生、门禁、资产登记与日更作业。"""

from __future__ import annotations

import pandas as pd

from app.data.catalog import AssetCatalog
from app.data.fundamentals.derive import derive_metrics
from app.data.fundamentals.pit import asof_facts, pit_align_financials
from app.data.jobs.fundamentals_daily import run_fundamentals_update
from app.data.lake import read_partition
from app.data.quality import check_financials
from app.data.seed import seed_catalog
from app.data.service import DataService
from app.data.sources.adapters.mock import MockFinancialSource


def _calendar() -> list[str]:
    return ["2023-04-28", "2023-05-02", "2023-08-30", "2023-08-31"]


def test_pit_uses_next_trading_day() -> None:
    raw = pd.DataFrame([{
        "symbol": "SH600000", "report_period": "2023-03-31",
        "report_type": "1", "ann_date": "2023-04-28", "f_ann_date": "2023-04-28",
        "update_flag": "1", "source": "mock", "revenue": 1.0,
    }])
    aligned = pit_align_financials(raw, _calendar())

    assert aligned.loc[0, "available_at"] == "2023-04-28"
    assert aligned.loc[0, "effective_trade_date"] == "2023-05-02"


def test_asof_never_sees_future_filing() -> None:
    raw = pd.DataFrame([
        {"symbol": "SH600000", "report_period": "2023-03-31",
         "ann_date": "2023-04-28", "f_ann_date": "2023-04-28",
         "effective_trade_date": "2023-04-28", "update_flag": "1",
         "source": "mock", "revenue": 1.0},
        {"symbol": "SH600000", "report_period": "2023-06-30",
         "ann_date": "2023-08-30", "f_ann_date": "2023-08-30",
         "effective_trade_date": "2023-08-31", "update_flag": "1",
         "source": "mock", "revenue": 2.0},
    ])

    before = asof_facts(raw, "2023-06-30", fields=["revenue"])
    after = asof_facts(raw, "2023-09-01", fields=["revenue"])

    assert before.loc[0, "value"] == 1.0
    assert after.loc[0, "value"] == 2.0


def test_derive_metrics_and_quality_gate() -> None:
    raw = MockFinancialSource().fetch_statements(
        "SH600000", "2022-01-01", "2024-12-31"
    )
    aligned = pit_align_financials(raw, [])
    report = check_financials(aligned)
    assert report.passed is True, [c.model_dump() for c in report.checks if not c.passed]

    facts = derive_metrics(aligned)
    fields = set(facts["field"])
    assert {"roe_ttm", "gross_margin", "debt_to_assets"} <= fields
    assert not facts.empty

    bad = aligned.copy()
    bad["available_at"] = bad["report_period"]
    bad["effective_trade_date"] = bad["report_period"]
    bad_report = check_financials(bad)
    assert bad_report.passed is False
    assert "pit_next_trading_day" in {
        c.name for c in bad_report.checks if not c.passed
    }


def test_fundamentals_job_writes_facts(tmp_path) -> None:
    result = run_fundamentals_update(
        tmp_path / "lake",
        source=MockFinancialSource(),
        symbols=["SH600000"],
        start="2022-01-01",
        end="2024-12-31",
        calendar=[],
    )

    assert result["success"] is True, result
    facts = read_partition(tmp_path / "lake", "facts")
    assert not facts.empty
    assert "roe_ttm" in set(facts["field"])


def test_seed_registers_pit_factors() -> None:
    service = DataService(catalog=AssetCatalog())
    seed_catalog(service)

    source = service.catalog.require("ds:fin_cn")
    assert source.point_in_time is True
    assert source.available_date_field == "available_at"

    factor = service.catalog.require("factor:roe_ttm")
    assert factor.kind == "TABLE_COL"
    assert factor.table_ref == "ds:fin_cn"
    assert factor.performance.ic_mean is None
