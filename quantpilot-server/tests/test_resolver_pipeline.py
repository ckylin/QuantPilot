"""W3 — DataFoundry 数据集解析结果进入 StrategySpec。"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.data import get_data_service, seed_catalog
from app.orchestration import TaskService
from app.schemas import StrategySpec
from app.services.executor.sandbox import SandboxExecutor
from app.services.llm.provider import OfflineProvider


def _spec() -> StrategySpec:
    return StrategySpec.model_validate({
        "spec_version": "0.1",
        "meta": {"name": "数据集接入测试", "intent": "验证 dataset_ref 生效"},
        "universe": {"type": "builtin", "name": "csi300"},
        "date_range": {"start": "2015-01-01", "end": "2024-12-31"},
        "rebalance": {"freq": "month"},
        "signal": {
            "type": "model",
            "model": {
                "type": "lgbm",
                "features": "alpha158",
                "segments": {
                    "train": ["2015-01-01", "2020-12-31"],
                    "test": ["2021-01-01", "2024-12-31"],
                },
            },
        },
        "portfolio": {"selection": "topk", "topk": 20, "weighting": "equal"},
    })


@pytest.fixture
def service() -> TaskService:
    seed_catalog(get_data_service())
    return TaskService(
        provider=OfflineProvider(),
        executor=SandboxExecutor(
            runner="fake",
            fake_runner=lambda *_args: ("", "", 0, False),
        ),
    )


def test_dataset_ref_resolves_into_spec(service: TaskService,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "dataset_resolver_enabled", True)
    spec = _spec()

    service._apply_asset_refs(spec, {"dataset_ref": "dataset://momentum_cn"})

    assert spec.signal.model is not None
    assert spec.signal.model.dataset_ref == "dataset://momentum_cn"
    assert spec.signal.model.features == "custom"
    assert len(spec.signal.model.signals or []) == 3
    assert "$close/Ref($close,20)-1" in (spec.signal.model.signals or [])
    assert spec.signal.model.segments.train[1].isoformat() == "2020-12-31"


def test_dataset_ref_flag_off_keeps_legacy_behavior(service: TaskService,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "dataset_resolver_enabled", False)
    spec = _spec()

    service._apply_asset_refs(spec, {"dataset_ref": "dataset://momentum_cn"})

    assert spec.signal.model is not None
    assert spec.signal.model.dataset_ref == "dataset://momentum_cn"
    assert spec.signal.model.features == "alpha158"
    assert spec.signal.model.signals is None
