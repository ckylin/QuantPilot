"""W2 — qlib 数据健康检查与执行前门禁。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from app.data.quality import check_qlib
from app.data.snapshot import load_manifest, write_manifest
from app.services.executor.sandbox import RESULT_MARKER, SandboxExecutor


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


def test_preflight_uses_backtest_end_not_wall_clock(tmp_data_dir: Path, monkeypatch) -> None:
    """固定历史区间回测：数据末日 2024-01-03，回测区间也到 2024-01-03。

    即使墙上时钟已是 2024-02-20（远超 block=3），只要以回测末日为基准，
    lag=0 就该放行。这是 qlib 行情"滞后 8 天"误阻断的根因修复。
    """
    from app.core.config import settings

    write_manifest(tmp_data_dir, source="test")
    monkeypatch.setattr(settings, "qlib_preflight_enabled", True)
    monkeypatch.setattr(settings, "data_snapshot_path", "")
    monkeypatch.setattr(settings, "stale_days_warn", 1)
    monkeypatch.setattr(settings, "stale_days_block", 3)
    executor = SandboxExecutor(runner="local", data_dir=tmp_data_dir)

    # 回测末日 = 数据末日：放行（即便按墙上时钟已陈旧）
    assert executor._preflight_error(as_of=date(2024, 1, 3)) is None
    # 未传 as_of 时回落墙上时钟，严格阈值下会被陈旧门禁挡住（保留原行为）
    assert "freshness" in (executor._preflight_error() or "")


def test_preflight_blocks_when_backtest_exceeds_data(tmp_data_dir: Path, monkeypatch) -> None:
    """真正的保护仍在：回测区间末日超出数据末日，必须照常阻断。"""
    from app.core.config import settings

    write_manifest(tmp_data_dir, source="test")
    monkeypatch.setattr(settings, "qlib_preflight_enabled", True)
    monkeypatch.setattr(settings, "data_snapshot_path", "")
    monkeypatch.setattr(settings, "stale_days_warn", 1)
    monkeypatch.setattr(settings, "stale_days_block", 3)
    executor = SandboxExecutor(runner="local", data_dir=tmp_data_dir)

    error = executor._preflight_error(as_of=date(2024, 2, 20))
    assert error is not None
    assert "freshness" in error


def test_execute_passes_as_of_to_preflight(tmp_data_dir: Path, monkeypatch) -> None:
    """execute() 把 as_of 透传到门禁（fake runner 自身跳过门禁，故 spy 验证）。"""
    import json

    payload = {"status": "done", "metrics": {"annual_return": 0.1}}

    def fake(script, task_id, timeout):
        return RESULT_MARKER + json.dumps(payload), "", 0, False

    executor = SandboxExecutor(runner="fake", fake_runner=fake, data_dir=tmp_data_dir)
    seen: list[date | None] = []

    def spy(as_of=None):
        seen.append(as_of)
        return None

    monkeypatch.setattr(executor, "_preflight_error", spy)
    as_of = date(2024, 1, 3)
    result = executor.execute("print('x')", task_id="t1", as_of=as_of)
    assert result.success is True
    assert seen == [as_of]
