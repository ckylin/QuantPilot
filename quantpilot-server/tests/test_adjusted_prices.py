"""W4 — 后复权口径与旧因子兼容性。"""

from __future__ import annotations

from app.core.operators import validate_expression
from app.data.catalog import AssetCatalog
from app.data.schemas import DatasetDef
from app.data.seed import ADJUSTED_LABEL, LEGACY_LABEL, seed_catalog
from app.data.service import DataService


def test_adjclose_field_is_allowed() -> None:
    expr = "$adjclose/Ref($adjclose,20)-1"
    assert validate_expression(expr) == []


def test_seed_keeps_old_factors_and_adds_adjusted_variants() -> None:
    service = DataService(catalog=AssetCatalog())
    seed_catalog(service)

    old = service.catalog.require("factor:momentum_20d")
    adjusted = service.catalog.require("factor:momentum_20d_adj")

    assert old.expression == "$close/Ref($close,20)-1"
    assert adjusted.expression == "$adjclose/Ref($adjclose,20)-1"
    assert adjusted.performance.ic_mean is None
    assert "复权" in adjusted.tags


def test_dataset_default_and_seed_labels() -> None:
    service = DataService(catalog=AssetCatalog())
    seed_catalog(service)

    dataset = DatasetDef.model_validate({
        "asset_id": "dataset:x",
        "name": "x",
        "universe_ref": "univ:csi300",
        "factor_refs": ["factor:y"],
        "segments": {
            "train": ["2020-01-01", "2021-01-01"],
            "test": ["2021-01-02", "2022-01-01"],
        },
    })
    assert dataset.label == ADJUSTED_LABEL

    alpha = service.catalog.require("dataset:alpha158_cn")
    momentum = service.catalog.require("dataset:momentum_cn")
    assert alpha.label == LEGACY_LABEL
    assert momentum.label == LEGACY_LABEL
