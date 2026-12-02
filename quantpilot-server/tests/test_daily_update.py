"""W7 — 日更任务：校验、原子切换、失败回滚与状态文件。"""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import pytest

from app.core.config import settings
from app.data.jobs import daily_update


@pytest.fixture
def patched_swap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daily_update, "swap_active", lambda data_dir, staging: "mock")


def test_daily_update_success(tmp_path, tmp_data_dir: Path,
                              monkeypatch: pytest.MonkeyPatch,
                              patched_swap: None) -> None:
    monkeypatch.setattr(settings, "stale_days_warn", 10000)
    monkeypatch.setattr(settings, "stale_days_block", 10000)
    active = tmp_path / "active"
    active.mkdir()

    def fetch(staging: Path) -> None:
        shutil.copytree(tmp_data_dir, staging, dirs_exist_ok=True)

    result = daily_update.run_daily_update(
        active,
        lake_root=tmp_path / "lake",
        fetch_fn=fetch,
        today=date(2024, 1, 4),
    )

    assert result["success"] is True
    assert result["snapshot_id"].startswith("2024-01-03-")
    assert result["swap_method"] == "mock"
    status = daily_update.get_last_update(active)
    assert status is not None and status["success"] is True


def test_daily_update_bad_data_rolls_back(tmp_path, monkeypatch: pytest.MonkeyPatch,
                                          patched_swap: None) -> None:
    monkeypatch.setattr(settings, "stale_days_warn", 10000)
    monkeypatch.setattr(settings, "stale_days_block", 10000)
    active = tmp_path / "active"
    active.mkdir()

    def bad_fetch(staging: Path) -> None:
        (staging / "empty").mkdir()

    result = daily_update.run_daily_update(
        active, lake_root=tmp_path / "lake", fetch_fn=bad_fetch,
        today=date(2024, 1, 4),
    )

    assert result["success"] is False
    assert result["error"]  # 日历缺失/门禁失败均属预期
    assert active.is_dir()
    assert not list(tmp_path.glob(".active-staging-*"))
    assert daily_update.get_last_update(active)["success"] is False


def test_concurrent_update_blocked(tmp_path) -> None:
    active = tmp_path / "active"
    active.mkdir()
    (tmp_path / ".active.update.lock").write_text("", encoding="utf-8")

    with pytest.raises(RuntimeError, match="已有数据更新任务"):
        daily_update.run_daily_update(active, fetch_fn=lambda _staging: None)
