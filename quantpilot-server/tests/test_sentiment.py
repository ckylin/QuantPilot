"""P2-3 — 舆情 PIT 与 LLM 派生因子。"""

from __future__ import annotations

from app.data.catalog import AssetCatalog
from app.data.fundamentals.pit import align_published_at
from app.data.jobs.sentiment_daily import run_sentiment_update
from app.data.lake import read_partition
from app.data.seed import seed_catalog
from app.data.service import DataService
from app.data.sources.sentiment import MockSentimentSource, score_sentiment


def test_keyword_sentiment_scores() -> None:
    items = MockSentimentSource().fetch("SH600000", "2024-01-01", "2024-01-31")
    scored = score_sentiment(items)

    assert scored.loc[0, "sentiment_score"] > 0
    assert scored.loc[1, "sentiment_score"] < 0
    assert scored["score_source"].eq("keyword").all()


def test_publication_time_uses_next_trading_day() -> None:
    items = MockSentimentSource().fetch("SH600000", "2024-01-01", "2024-01-31")
    aligned = align_published_at(
        items, ["2024-01-02", "2024-01-03", "2024-01-04"]
    )
    assert aligned.loc[0, "effective_trade_date"] == "2024-01-03"


def test_sentiment_job_and_factor(tmp_path) -> None:
    result = run_sentiment_update(
        tmp_path / "lake",
        symbols=["SH600000"],
        start="2024-01-01",
        end="2024-01-31",
        calendar=[],
        source=MockSentimentSource(),
    )
    assert result["success"] is True, result
    panel = read_partition(tmp_path / "lake", "sentiment")
    assert not panel.empty
    assert "sentiment_score" in panel.columns

    catalog = AssetCatalog()
    seed_catalog(DataService(catalog=catalog))
    factor = catalog.require("factor:sentiment_score")
    assert factor.kind == "LLM_DERIVED"
    assert factor.table_ref == "ds:sentiment_cn"
