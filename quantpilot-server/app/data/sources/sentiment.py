"""P2-3 — announcement/news source and LLM-derived sentiment scores."""

from __future__ import annotations

from typing import Any, Protocol

import pandas as pd

POSITIVE = ("增长", "盈利", "超预期", "中标", "增持", "回购", "利好")
NEGATIVE = ("亏损", "下滑", "减持", "处罚", "问询", "违约", "风险")


class SentimentSource(Protocol):
    name: str

    def fetch(self, symbol: str, start: str, end: str) -> pd.DataFrame: ...


class MockSentimentSource:
    name = "mock_sentiment"

    def fetch(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        return pd.DataFrame([
            {
                "published_at": "2024-01-02T18:30:00",
                "symbol": symbol,
                "title": "公司发布业绩预增公告，净利润大幅增长",
                "source": "mock_announcement",
                "raw_id": f"mock:{symbol}:1",
            },
            {
                "published_at": "2024-01-03T09:10:00",
                "symbol": symbol,
                "title": "股东拟减持股份，存在短期压力",
                "source": "mock_news",
                "raw_id": f"mock:{symbol}:2",
            },
        ])


def score_sentiment(items: pd.DataFrame,
                    llm_provider: Any | None = None) -> pd.DataFrame:
    """Score text in [-1, 1]; use LLM when available, keyword fallback otherwise."""
    out = items.copy()
    scores: list[float] = []
    for _, row in out.iterrows():
        text = str(row.get("title", ""))
        if llm_provider is not None:
            try:
                response = llm_provider.generate(
                    system="只输出一个 -1 到 1 之间的数字，表示文本情绪。",
                    user=text,
                    temperature=0.0,
                )
                scores.append(max(-1.0, min(1.0, float(str(response).strip()))))
                continue
            except Exception:
                pass
        positive = sum(word in text for word in POSITIVE)
        negative = sum(word in text for word in NEGATIVE)
        scores.append(float((positive - negative) / max(1, positive + negative)))
    out["sentiment_score"] = scores
    out["score_source"] = "llm" if llm_provider is not None else "keyword"
    return out


def get_sentiment_source(name: str = "mock") -> SentimentSource:
    if name == "mock":
        return MockSentimentSource()
    raise ValueError(f"未知舆情数据源: {name}")
