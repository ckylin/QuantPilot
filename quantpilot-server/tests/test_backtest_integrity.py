"""W5 — 回测口径：T-1 信号 + 次日开盘成交 + 限幅 + 滑点。"""

from __future__ import annotations

import copy

from app.core.config import settings
from app.schemas import StrategySpec
from app.services.llm.codegen_service import CodeGenerator
from app.services.llm.prompt_loader import PromptLoader


def _model_spec(base_spec: dict) -> StrategySpec:
    spec = copy.deepcopy(base_spec)
    spec["signal"] = {
        "type": "model",
        "model": {
            "type": "lgbm",
            "segments": {
                "train": ["2020-01-01", "2022-12-31"],
                "test": ["2023-01-01", "2024-12-31"],
            },
        },
    }
    return StrategySpec.model_validate(spec)


def test_expression_template_t1_open(base_spec, monkeypatch) -> None:
    monkeypatch.setattr(settings, "backtest_integrity_version", "t1_open")
    code = CodeGenerator(None, PromptLoader()).render_deterministic(
        StrategySpec.model_validate(base_spec)
    )

    assert "INTEGRITY_VERSION = 't1_open'" in code
    assert 'scores.groupby(level="instrument").shift(1)' in code
    assert 'deal_price = "open"' in code
    assert 'cost.get("limit_threshold", 0.095)' in code
    assert "/ 10000.0" in code
    assert "{{INTEGRITY_VERSION}}" not in code
    assert "{{PROVIDER_URI}}" not in code


def test_expression_template_legacy(base_spec, monkeypatch) -> None:
    monkeypatch.setattr(settings, "backtest_integrity_version", "legacy")
    code = CodeGenerator(None, PromptLoader()).render_deterministic(
        StrategySpec.model_validate(base_spec)
    )
    assert "INTEGRITY_VERSION = 'legacy'" in code
    assert 'deal_price = "close"' in code


def test_model_template_t1_open(base_spec, monkeypatch) -> None:
    monkeypatch.setattr(settings, "backtest_integrity_version", "t1_open")
    code = CodeGenerator(None, PromptLoader()).render_deterministic(_model_spec(base_spec))

    assert "INTEGRITY_VERSION = 't1_open'" in code
    assert 'pred_score.groupby(level="instrument").shift(1)' in code
    assert 'deal_price = "open" if INTEGRITY_VERSION == "t1_open"' in code
    assert 'cost.get("limit_threshold", 0.095)' in code


def test_cost_schema_accepts_slippage_and_limit() -> None:
    spec = StrategySpec.model_validate({
        "spec_version": "0.1",
        "meta": {"name": "成本参数", "intent": "测试"},
        "universe": {"type": "builtin", "name": "csi300"},
        "date_range": {"start": "2020-01-01", "end": "2024-12-31"},
        "rebalance": {"freq": "month"},
        "signal": {"type": "expression", "expression": "$close/Ref($close,20)-1"},
        "portfolio": {"selection": "topk", "topk": 10, "weighting": "equal"},
        "cost": {"open_cost": 0.001, "close_cost": 0.001,
                 "min_cost": 5.0, "slippage_bps": 8.0, "limit_threshold": 0.2},
    })
    assert spec.cost.slippage_bps == 8.0
    assert spec.cost.limit_threshold == 0.2
