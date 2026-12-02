"""W0 — 配置基线与环境变量覆盖测试。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.core.config import Settings

NEW_FIELDS = (
    "data_snapshot_path",
    "stale_days_warn",
    "stale_days_block",
    "qlib_preflight_enabled",
    "dataset_resolver_enabled",
    "backtest_integrity_version",
    "qlib_cache_dir",
    "data_versions_keep",
    "financial_source",
    "tushare_token",
    "fin_universes",
)


@pytest.fixture
def clean_qp_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离真实 .env / 环境变量，保证默认值测试可重复。"""
    for key in [key for key in os.environ if key.startswith("QP_")]:
        monkeypatch.delenv(key, raising=False)


def test_new_settings_defaults(clean_qp_env: None) -> None:
    settings = Settings(_env_file=None)

    assert settings.data_snapshot_path == ""
    assert settings.stale_days_warn == 1
    assert settings.stale_days_block == 3
    assert settings.stale_days_warn <= settings.stale_days_block
    assert settings.qlib_preflight_enabled is True
    assert settings.dataset_resolver_enabled is True
    assert settings.backtest_integrity_version == "legacy"
    assert settings.qlib_cache_dir == ""
    assert settings.data_versions_keep == 5
    assert settings.financial_source == "mock"
    assert settings.tushare_token == ""
    assert settings.fin_universes == "csi300,csi500"


def test_new_settings_env_override(clean_qp_env: None,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QP_STALE_DAYS_WARN", "2")
    monkeypatch.setenv("QP_STALE_DAYS_BLOCK", "5")
    monkeypatch.setenv("QP_QLIB_PREFLIGHT_ENABLED", "false")
    monkeypatch.setenv("QP_DATASET_RESOLVER_ENABLED", "false")
    monkeypatch.setenv("QP_BACKTEST_INTEGRITY_VERSION", "t1_open")
    monkeypatch.setenv("QP_DATA_VERSIONS_KEEP", "9")
    monkeypatch.setenv("QP_FINANCIAL_SOURCE", "tushare")
    monkeypatch.setenv("QP_FIN_UNIVERSES", "csi300")

    settings = Settings(_env_file=None)

    assert settings.stale_days_warn == 2
    assert settings.stale_days_block == 5
    assert settings.qlib_preflight_enabled is False
    assert settings.dataset_resolver_enabled is False
    assert settings.backtest_integrity_version == "t1_open"
    assert settings.data_versions_keep == 9
    assert settings.financial_source == "tushare"
    assert settings.fin_universes == "csi300"


def test_env_example_covers_new_settings() -> None:
    example = Path(__file__).resolve().parents[1] / ".env.example"
    text = example.read_text(encoding="utf-8")

    missing = [
        f"QP_{field.upper()}="
        for field in NEW_FIELDS
        if f"QP_{field.upper()}=" not in text
    ]
    assert missing == [], f".env.example 缺少配置项: {missing}"
