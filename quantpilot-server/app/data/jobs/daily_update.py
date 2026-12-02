"""Daily data update job: fetch -> validate -> atomic swap -> ledger."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from app.core.config import PROJECT_ROOT, settings
from app.data.lake import DEFAULT_LAKE_ROOT, write_partition
from app.data.quality import check_qlib
from app.data.snapshot import load_manifest, write_manifest
from app.data.versions import prune_old_versions

FetchFn = Callable[[Path], None]


def _status_path(data_dir: Path) -> Path:
    return data_dir.parent / "update_status.json"


def _default_fetch(staging: Path) -> None:
    """Fallback: re-download the full community package via prepare_data.sh."""
    script = PROJECT_ROOT / "sandbox" / "prepare_data.sh"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    subprocess.run(["bash", str(script), str(staging)], check=True, env=env)


def swap_active(data_dir: Path, staging: Path) -> str:
    """Atomically point ``data_dir`` at ``staging``; keep the old data as backup."""
    backup = data_dir.parent / f".{data_dir.name}-backup"
    if backup.is_symlink() or backup.is_file():
        backup.unlink()
    elif backup.is_dir():
        shutil.rmtree(backup)

    if data_dir.is_symlink() or data_dir.is_file():
        data_dir.unlink()
    elif data_dir.is_dir():
        data_dir.rename(backup)

    try:
        os.symlink(staging.name, data_dir, target_is_directory=True)
        return "symlink"
    except OSError:
        # Windows without symlink privilege: directory junction needs no admin.
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(data_dir), str(staging)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"无法切换数据目录: {proc.stderr.strip()}")
        return "junction"


def run_daily_update(
    data_dir: str | Path,
    lake_root: str | Path = DEFAULT_LAKE_ROOT,
    fetch_fn: FetchFn | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Run one update cycle. Returns a status dict; never raises on bad data."""
    data_dir = Path(data_dir)
    data_dir.parent.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir.parent / f".{data_dir.name}.update.lock"
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise RuntimeError("已有数据更新任务在运行") from exc

    started = datetime.now().isoformat(timespec="seconds")
    staging = data_dir.parent / (
        f".{data_dir.name}-staging-{datetime.now().strftime('%Y%m%dT%H%M%S%f')}"
    )
    result: dict[str, Any] = {
        "success": False,
        "data_dir": str(data_dir),
        "started_at": started,
        "snapshot_id": None,
        "error": None,
    }
    swapped = False

    try:
        staging.mkdir(parents=True, exist_ok=False)
        (fetch_fn or _default_fetch)(staging)

        try:
            manifest = load_manifest(staging)
        except (OSError, ValueError):
            manifest = None
        if manifest is None:
            write_manifest(staging, source="daily_update")
            manifest = load_manifest(staging)

        report = check_qlib(
            staging,
            manifest=manifest,
            today=today,
            warn_days=settings.stale_days_warn,
            block_days=settings.stale_days_block,
        )
        if not report.passed:
            failed = [
                f"{c.name}: {c.detail}"
                for c in report.checks
                if not c.passed and c.severity == "error"
            ]
            raise RuntimeError("数据门禁未通过: " + "; ".join(failed))

        swap_method = swap_active(data_dir, staging)
        swapped = True
        pruned = prune_old_versions(data_dir, keep=settings.data_versions_keep)

        write_partition(lake_root, "updates", today or date.today(), pd.DataFrame([{
            "snapshot_id": manifest["snapshot_id"],
            "last_trade_date": manifest["last_trade_date"],
            "source": manifest.get("source", "unknown"),
            "swap_method": swap_method,
            "staging_dir": staging.name,
            "updated_at": started,
        }]))

        result.update({
            "success": True,
            "snapshot_id": manifest["snapshot_id"],
            "last_trade_date": manifest["last_trade_date"],
            "swap_method": swap_method,
            "pruned_versions": pruned,
        })
    except Exception as exc:
        result["error"] = str(exc)
        if not swapped:
            shutil.rmtree(staging, ignore_errors=True)
    finally:
        result["finished_at"] = datetime.now().isoformat(timespec="seconds")
        _status_path(data_dir).write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.close(lock_fd)
        lock_path.unlink(missing_ok=True)

    return result


def get_last_update(data_dir: str | Path) -> dict[str, Any] | None:
    path = _status_path(Path(data_dir))
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="运行一次数据日更")
    parser.add_argument("--data-dir", default=settings.qlib_provider_uri)
    parser.add_argument("--lake-root", default=str(DEFAULT_LAKE_ROOT))
    args = parser.parse_args()

    result = run_daily_update(args.data_dir, lake_root=args.lake_root)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result["success"] else 1)


if __name__ == "__main__":
    _main()
