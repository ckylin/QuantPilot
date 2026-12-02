"""W9 — 停牌/ST/板块状态过滤与限幅。"""

from __future__ import annotations

import pandas as pd

from app.core.config import settings
from app.data.lake import write_partition
from app.data.market_status import (
    limit_threshold_for,
    portfolio_limit_threshold,
    tradable_symbols,
)
from app.schemas import StrategySpec
from app.services.llm.codegen_service import CodeGenerator
from app.services.llm.prompt_loader import PromptLoader
from app.tracking.engine import Bar, classify_bar


def _seed_status(root) -> None:
    write_partition(root, "status", "2024-01-02", pd.DataFrame([
        {"symbol": "SH600000", "suspended": False, "is_st": False, "board": "SH"},
        {"symbol": "SH600001", "suspended": True, "is_st": False, "board": "SH"},
        {"symbol": "SH600002", "suspended": False, "is_st": True, "board": "SH"},
    ]))


def test_tradable_symbols_filters_suspended(tmp_path) -> None:
    _seed_status(tmp_path)
    result = tradable_symbols(
        ["SH600000", "SH600001"], lake_root=tmp_path, trade_date="2024-01-02"
    )
    assert result == ["SH600000"]


def test_limit_thresholds(tmp_path) -> None:
    assert limit_threshold_for("SH600000") == 0.10
    assert limit_threshold_for("SH688001") == 0.20
    assert limit_threshold_for("SZ300001") == 0.20
    assert limit_threshold_for("BJ430001") == 0.30
    assert limit_threshold_for("SH600002", is_st=True) == 0.05

    _seed_status(tmp_path)
    value = portfolio_limit_threshold(
        ["SH600000", "SH600002"], lake_root=tmp_path,
        trade_date="2024-01-02", default=0.095,
    )
    assert value == 0.05


def test_generated_code_contains_status_filter(base_spec, monkeypatch) -> None:
    monkeypatch.setattr(settings, "qlib_provider_uri", "/custom/qlib")
    code = CodeGenerator(None, PromptLoader()).render_deterministic(
        StrategySpec.model_validate(base_spec)
    )
    assert "STATUS_PATH = " in code
    assert "{{STATUS_PATH}}" not in code
    assert "_apply_market_status(" in code
    assert "_status_limit_threshold(" in code


def test_classify_bar_distinguishes_states() -> None:
    bar = Bar(symbol="SH600000", open=10.0, close=10.0, prev_close=10.0)
    assert classify_bar(bar) == "ok"
    assert classify_bar(Bar("SH600000", 10.0, 10.0, 10.0, suspended=True)) == "suspended"
    assert classify_bar(None) == "gap"
