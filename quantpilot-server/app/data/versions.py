"""Helpers for versioned qlib data directories."""

from __future__ import annotations

import shutil
from pathlib import Path


def resolve_active(data_dir: str | Path) -> Path:
    """Resolve the active data directory to its concrete snapshot path."""
    return Path(data_dir).resolve()


def prune_old_versions(data_dir: str | Path, keep: int = 5) -> list[str]:
    """Keep at most ``keep`` staging/backup directories next to ``data_dir``."""
    data_dir = Path(data_dir)
    parent = data_dir.parent
    patterns = (f".{data_dir.name}-staging-*", f".{data_dir.name}-backup*")
    candidates = [
        path
        for pattern in patterns
        for path in parent.glob(pattern)
        if path != data_dir and (path.is_dir() or path.is_symlink())
    ]
    candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    removed: list[str] = []
    for path in candidates[keep:]:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        removed.append(str(path))
    return removed
