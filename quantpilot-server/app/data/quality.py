"""Quality gate — block bad data before it reaches a backtest.

Checks coverage, symbol validity, date sanity, missing rate and (critically)
PIT compliance. Errors block; warnings surface but don't block.
"""

from __future__ import annotations

import math
import struct
from datetime import date
from pathlib import Path

import pandas as pd

from app.data.schemas import DataSource, QualityCheck, QualityReport
from app.data.snapshot import assert_fresh, build_manifest, load_manifest

_SYMBOL_RE = __import__("re").compile(r"^(SH|SZ)\d{6}$")


def run_quality_checks(df: pd.DataFrame, expected_source: DataSource | None = None) -> QualityReport:
    checks: list[QualityCheck] = []

    # 1. 必要列
    has_symbol = "symbol" in df.columns
    has_date = "date" in df.columns
    checks.append(QualityCheck(
        name="required_columns",
        passed=has_symbol and has_date,
        detail=f"symbol={has_symbol}, date={has_date}",
    ))

    # 2. 数据量
    checks.append(QualityCheck(
        name="nonempty",
        passed=len(df) > 0,
        detail=f"{len(df)} 行",
    ))

    if has_symbol:
        # 3. 股票代码合法性
        bad = [s for s in df["symbol"].unique()[:1000] if not _SYMBOL_RE.match(str(s))]
        checks.append(QualityCheck(
            name="symbol_format",
            passed=len(bad) == 0,
            detail=f"非法代码 {len(bad)} 个: {bad[:3]}",
            severity="error" if len(bad) > 0 else "info",
        ))

    if has_date and len(df):
        # 4. 日期合法性 + 范围
        dates = pd.to_datetime(df["date"], errors="coerce")
        checks.append(QualityCheck(
            name="date_valid",
            passed=dates.notna().all(),
            detail=f"无效日期 {int(dates.isna().sum())} 条",
        ))
        if expected_source and (expected_source.coverage_start or expected_source.coverage_end):
            lo = dates.min()
            hi = dates.max()
            if expected_source.coverage_start:
                ok = lo >= pd.Timestamp(expected_source.coverage_start)
                checks.append(QualityCheck(name="coverage_start", passed=bool(ok),
                                           detail=f"实际起始 {lo.date()}",
                                           severity="warning"))
            if expected_source.coverage_end:
                ok = hi <= pd.Timestamp(expected_source.coverage_end)
                checks.append(QualityCheck(name="coverage_end", passed=bool(ok),
                                           detail=f"实际结束 {hi.date()}",
                                           severity="warning"))

    # 5. 缺失率（数据列）
    data_cols = [c for c in df.columns if c not in ("symbol", "date") and not c.startswith("_raw_")]
    if data_cols:
        missing = df[data_cols].isna().mean().mean()
        checks.append(QualityCheck(
            name="missing_rate",
            passed=missing <= 0.5,
            detail=f"平均缺失率 {missing:.1%}",
            severity="error" if missing > 0.5 else "warning",
        ))

    # 6. PIT 合规：声称 PIT 的数据源必须有可用日字段（标准化后会变 _raw_*）
    kind = str(getattr(expected_source.kind, "value", expected_source.kind)) if expected_source else ""
    if expected_source and expected_source.point_in_time and kind in ("api_external", "llm_derived"):
        pit_ok = bool(expected_source.available_date_field)
        checks.append(QualityCheck(
            name="pit_compliance",
            passed=pit_ok,
            detail=f"available_date_field={expected_source.available_date_field}",
        ))

    asset_id = expected_source.asset_id if expected_source else "unknown"
    return QualityReport(asset_id=asset_id, checks=checks)


def _text_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def _qlib_fields(provider: Path) -> set[str]:
    features = provider / "features"
    if not features.is_dir():
        return set()
    return {
        p.name[:-len(".day.bin")] if p.name.endswith(".day.bin") else p.name
        for p in features.glob("*/*.bin")
    }


def _sample_non_finite(provider: Path, limit: int = 5) -> int:
    """Sample a few binary files for NaN/Inf without loading the whole dataset."""
    features = provider / "features"
    if not features.is_dir():
        return 0
    bad = 0
    paths = sorted(features.glob("*/*.bin"))[:limit]
    for path in paths:
        raw = path.read_bytes()[:64]
        if len(raw) < 4:
            continue
        count = len(raw) // 4
        values = struct.unpack(f"<{count}f", raw[:count * 4])
        bad += sum(1 for value in values if not math.isfinite(value))
    return bad


def check_qlib(provider_uri: str | Path, manifest: dict | None = None,
               today: date | None = None,
               warn_days: int = 1, block_days: int = 3,
               require_fresh: bool = True) -> QualityReport:
    """Health checks for the qlib directory actually consumed by backtests.

    ``require_fresh=False`` 用于**固定历史区间**的离线评测（模型基准评测）：
    最后一天的数据新不新，与 2023-2024 区间的 IC 无关，此时新鲜度只报告不阻断；
    日历连续性、标的与特征对齐、字段完整性等结构检查仍然生效。
    """
    provider = Path(provider_uri)
    checks: list[QualityCheck] = []

    calendar = _text_lines(provider / "calendars" / "day.txt")
    checks.append(QualityCheck(
        name="calendar_present",
        passed=bool(calendar),
        detail=f"{len(calendar)} 个交易日",
    ))

    if calendar:
        parsed: list[date] = []
        for item in calendar:
            try:
                parsed.append(date.fromisoformat(item[:10]))
            except ValueError:
                continue
        gaps = [(b - a).days for a, b in zip(parsed, parsed[1:])]
        max_gap = max(gaps, default=0)
        checks.append(QualityCheck(
            name="calendar_continuity",
            # A 股春节休市最长 9 个自然日，加上前后周末（尤其 2000 年代初）
            # 会到 17 天；阈值 10 会把正常长假误报成数据断档。
            passed=max_gap <= 20,
            detail=f"最大间隔 {max_gap} 天",
            severity="warning",
        ))

    instruments = _text_lines(provider / "instruments" / "all.txt")
    features = provider / "features"
    feature_symbols = (
        len([p for p in features.iterdir() if p.is_dir()])
        if features.is_dir() else 0
    )
    checks.append(QualityCheck(
        name="instrument_feature_match",
        passed=bool(instruments) and len(instruments) == feature_symbols,
        detail=f"instruments={len(instruments)}, feature_symbols={feature_symbols}",
    ))

    fields = _qlib_fields(provider)
    required = {"open", "high", "low", "close", "volume"}
    missing = sorted(required - fields)
    checks.append(QualityCheck(
        name="required_fields",
        passed=not missing,
        detail=f"缺失字段: {missing}" if missing else f"字段数 {len(fields)}",
    ))

    if manifest is None:
        try:
            manifest = load_manifest(provider)
        except (OSError, ValueError):
            manifest = None

    if manifest is None:
        checks.append(QualityCheck(
            name="manifest_present",
            passed=False,
            detail="未找到 manifest.json，数据版本不可追溯",
        ))
    else:
        fresh = assert_fresh(
            manifest, today=today, warn_days=warn_days, block_days=block_days
        )
        stale = fresh["freshness"] == "stale"
        detail = f"滞后 {fresh['lag_trading_days']} 个交易日 ({fresh['freshness']})"
        if stale and not require_fresh:
            detail += "；离线评测不要求最新"
        checks.append(QualityCheck(
            name="freshness",
            passed=(not stale) or (not require_fresh),
            detail=detail,
            severity="error" if (stale and require_fresh) else "warning",
        ))
        try:
            current = build_manifest(provider)
            same = current.get("checksum") == manifest.get("checksum")
        except (OSError, ValueError) as exc:
            same, exc_msg = False, str(exc)
        else:
            exc_msg = ""
        checks.append(QualityCheck(
            name="manifest_checksum",
            passed=same,
            detail=exc_msg or ("文件树指纹一致" if same else "数据已变更，manifest 过期"),
        ))

    bad_values = _sample_non_finite(provider)
    checks.append(QualityCheck(
        name="binary_sample_finite",
        passed=bad_values == 0,
        detail=f"抽样发现 {bad_values} 个非有限值",
        severity="warning",
    ))

    return QualityReport(asset_id=f"qlib:{provider.name}", checks=checks)


def check_financials(df: pd.DataFrame, calendar: list[str] | None = None) -> QualityReport:
    """PIT and coverage gates for normalized financial statements (P2-1)."""
    checks: list[QualityCheck] = []

    required = {"symbol", "report_period", "available_at", "effective_trade_date"}
    missing = sorted(required - set(df.columns))
    checks.append(QualityCheck(
        name="required_columns",
        passed=not missing,
        detail=f"缺失字段: {missing}" if missing else "必要字段齐全",
    ))

    if not missing and len(df):
        available = pd.to_datetime(df["available_at"], errors="coerce")
        effective = pd.to_datetime(df["effective_trade_date"], errors="coerce")
        checks.append(QualityCheck(
            name="available_date_valid",
            passed=bool(available.notna().all()),
            detail=f"缺失公告日 {int(available.isna().sum())} 条",
        ))
        strict_later = (effective > available).fillna(False)
        checks.append(QualityCheck(
            name="pit_next_trading_day",
            passed=bool(strict_later.all()),
            detail=f"生效日未严格晚于公告日 {int((~strict_later).sum())} 条",
        ))
        if calendar is not None:
            allowed = {str(item)[:10] for item in calendar}
            in_calendar = effective.dt.strftime("%Y-%m-%d").isin(allowed).fillna(False)
            checks.append(QualityCheck(
                name="effective_in_calendar",
                passed=bool(in_calendar.all()),
                detail=f"非交易日生效 {int((~in_calendar).sum())} 条",
                severity="warning",
            ))

    if "report_type" in df.columns and len(df):
        consolidated = df["report_type"].astype(str).isin({"1", "合并", "合并期末"})
        checks.append(QualityCheck(
            name="consolidated_only",
            passed=bool(consolidated.all()),
            detail=f"非合并报表 {int((~consolidated).sum())} 条",
        ))

    core = ["revenue", "net_profit", "ocf", "total_assets", "total_equity"]
    present = [field for field in core if field in df.columns]
    if present:
        coverage = 1.0 - float(df[present].isna().mean().mean())
        checks.append(QualityCheck(
            name="core_field_coverage",
            passed=coverage >= 0.50,
            detail=f"核心字段覆盖率 {coverage:.1%}",
            severity="error" if coverage < 0.50 else "warning",
        ))

    if "update_flag" in df.columns:
        valid = df["update_flag"].astype(str).isin({"0", "1"})
        checks.append(QualityCheck(
            name="update_flag_valid",
            passed=bool(valid.all()),
            detail=f"非法 update_flag {int((~valid).sum())} 条",
        ))

    return QualityReport(asset_id="ds:fin_cn", checks=checks)
