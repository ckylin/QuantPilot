"""W2 — qlib 数据健康检查与执行前门禁。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from app.data.quality import check_qlib
from app.data.snapshot import load_manifest, write_manifest
from app.services.executor.sandbox import SandboxExecutor


def _names(report) -> set[str]:
    return {check.name for check in report.checks if not check.passed}


def test_healthy_qlib_dir_passes(tmp_data_dir: Path) -> None:
    write_manifest(tmp_data_dir, source="test")
    manifest = load_manifest(tmp_data_dir)

    report = check_qlib(
        tmp_data_dir,
        manifest=manifest,
        today=date(2024, 1, 4),
        warn_days=1,
        block_days=3,
    )

    assert report.passed is True, [c.model_dump() for c in report.checks if not c.passed]


def test_missing_manifest_blocks(tmp_data_dir: Path) -> None:
    report = check_qlib(tmp_data_dir, manifest=None, today=date(2024, 1, 4))
    assert report.passed is False
    assert "manifest_present" in _names(report)


def test_missing_required_field_blocks(tmp_data_dir: Path) -> None:
    write_manifest(tmp_data_dir, source="test")
    manifest = load_manifest(tmp_data_dir)
    (tmp_data_dir / "features" / "SH600000" / "close.day.bin").unlink()

    report = check_qlib(tmp_data_dir, manifest=manifest, today=date(2024, 1, 4))
    assert report.passed is False
    assert "required_fields" in _names(report)
    assert "manifest_checksum" in _names(report)


def test_stale_data_blocks(tmp_data_dir: Path) -> None:
    write_manifest(tmp_data_dir, source="test")
    manifest = load_manifest(tmp_data_dir)

    report = check_qlib(
        tmp_data_dir,
        manifest=manifest,
        today=date(2024, 2, 20),
        warn_days=1,
        block_days=3,
    )
    assert report.passed is False
    assert "freshness" in _names(report)


def test_executor_preflight_gate(tmp_data_dir: Path, monkeypatch) -> None:
    from app.core.config import settings

    write_manifest(tmp_data_dir, source="test")
    monkeypatch.setattr(settings, "qlib_preflight_enabled", True)
    monkeypatch.setattr(settings, "data_snapshot_path", "")
    monkeypatch.setattr(settings, "stale_days_warn", 10000)
    monkeypatch.setattr(settings, "stale_days_block", 10000)
    executor = SandboxExecutor(runner="local", data_dir=tmp_data_dir)

    assert executor._preflight_error() is None

    (tmp_data_dir / "features" / "SH600000" / "close.day.bin").unlink()
    error = executor._preflight_error()
    assert error is not None
    assert "qlib 数据门禁未通过" in error

    monkeypatch.setattr(settings, "qlib_preflight_enabled", False)
    assert executor._preflight_error() is None
