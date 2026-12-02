"""Data snapshot manifest — bind every backtest to a concrete data version.

A manifest is a small JSON file next to the qlib data directory. It records the
last trade date, instrument/field coverage and a deterministic fingerprint of
the file tree. The fingerprint is metadata-based (path + size), so it is fast
even for tens of thousands of qlib binary files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

MANIFEST_NAME = "manifest.json"
SCHEMA_VERSION = "1.0"


def _read_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def _calendar_dates(provider: Path) -> list[str]:
    return _read_lines(provider / "calendars" / "day.txt")


def _instrument_count(provider: Path) -> int:
    all_txt = provider / "instruments" / "all.txt"
    if all_txt.is_file():
        return len(_read_lines(all_txt))
    instruments = provider / "instruments"
    if not instruments.is_dir():
        return 0
    counts = [len(_read_lines(p)) for p in sorted(instruments.glob("*.txt"))]
    return max(counts, default=0)


def _feature_fields(provider: Path) -> list[str]:
    features = provider / "features"
    if not features.is_dir():
        return []
    fields = {
        p.name[:-len(".day.bin")] if p.name.endswith(".day.bin") else p.name
        for p in features.glob("*/*.bin")
    }
    return sorted(fields)


def _fingerprint(provider: Path) -> tuple[str, int]:
    """Build a deterministic fingerprint from file paths and sizes."""
    entries: list[str] = []
    for base in ("calendars", "instruments", "features"):
        root = provider / base
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if path.is_file():
                rel = path.relative_to(provider).as_posix()
                entries.append(f"{rel}:{path.stat().st_size}")
    payload = "\n".join(entries).encode("utf-8")
    return hashlib.sha256(payload).hexdigest(), len(entries)


def build_manifest(provider_uri: str | Path, source: str = "local") -> dict[str, Any]:
    """Inspect a qlib data directory and return a manifest dict."""
    provider = Path(provider_uri)
    if not provider.is_dir():
        raise FileNotFoundError(f"qlib 数据目录不存在: {provider}")

    calendar = _calendar_dates(provider)
    if not calendar:
        raise ValueError(f"交易日历为空或缺失: {provider / 'calendars' / 'day.txt'}")

    checksum, file_count = _fingerprint(provider)
    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": f"{calendar[-1]}-{checksum[:8]}",
        "source": source,
        "last_trade_date": calendar[-1],
        "calendar_start": calendar[0],
        "instrument_count": _instrument_count(provider),
        "feature_fields": _feature_fields(provider),
        "file_count": file_count,
        "checksum": checksum,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }


def manifest_path(provider_uri: str | Path,
                  override: str | Path | None = None) -> Path:
    if override:
        return Path(override)
    return Path(provider_uri) / MANIFEST_NAME


def write_manifest(provider_uri: str | Path, source: str = "local",
                   output: str | Path | None = None) -> Path:
    """Write a fresh manifest and return the file path."""
    manifest = build_manifest(provider_uri, source=source)
    path = manifest_path(provider_uri, output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def load_manifest(provider_uri: str | Path,
                  override: str | Path | None = None) -> dict[str, Any]:
    """Load a manifest; raise FileNotFoundError when absent."""
    path = manifest_path(provider_uri, override)
    if not path.is_file():
        raise FileNotFoundError(f"数据快照 manifest 不存在: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("snapshot_id", "last_trade_date", "checksum"):
        if key not in data:
            raise ValueError(f"manifest 缺少字段 {key}: {path}")
    return data


def data_last_date(provider_uri: str | Path | None = None,
                   override: str | Path | None = None) -> date | None:
    """Best-effort last trade date from the active qlib manifest.

    编译回测区间时用它封顶：窗口末日不能超过数据末日，否则回测会落到没有
    行情的将来日期上。manifest 缺失/损坏时返回 None（调用方回落到今天），
    不阻断——真正的数据门禁在沙箱执行前独立把关。
    """
    try:
        if provider_uri is None:
            from app.core.config import settings
            provider_uri = settings.qlib_provider_uri
        manifest = load_manifest(provider_uri, override)
        return date.fromisoformat(str(manifest["last_trade_date"]))
    except Exception:  # noqa: BLE001 - 尽力而为，绝不让元数据问题阻断编译
        return None


def _business_days_between(start: date, end: date) -> int:
    if end <= start:
        return 0
    count = 0
    current = start + timedelta(days=1)
    while current <= end:
        if current.weekday() < 5:
            count += 1
        current += timedelta(days=1)
    return count


def assert_fresh(manifest: dict[str, Any], today: date | None = None,
                 warn_days: int = 1, block_days: int = 3) -> dict[str, Any]:
    """Return freshness status without raising; caller decides whether to block."""
    today = today or date.today()
    last = date.fromisoformat(str(manifest["last_trade_date"]))
    lag = _business_days_between(last, today)
    if lag <= warn_days:
        freshness = "fresh"
    elif lag <= block_days:
        freshness = "warn"
    else:
        freshness = "stale"
    return {
        "snapshot_id": manifest.get("snapshot_id", "unknown"),
        "last_trade_date": str(last),
        "lag_trading_days": lag,
        "freshness": freshness,
        "warn_days": warn_days,
        "block_days": block_days,
    }


def _main() -> None:
    parser = argparse.ArgumentParser(description="构建 qlib 数据快照 manifest")
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="生成 manifest.json")
    build.add_argument("--provider-uri", required=True)
    build.add_argument("--source", default="local")
    build.add_argument("--output", default=None)
    args = parser.parse_args()

    if args.command == "build":
        path = write_manifest(args.provider_uri, source=args.source, output=args.output)
        print(f"已写入快照 manifest: {path}")


if __name__ == "__main__":
    _main()
