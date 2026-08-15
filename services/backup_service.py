"""Mahalliy SQLite bazasining xavfsiz, aylanuvchi zaxira nusxalari."""

import shutil
from datetime import datetime
from pathlib import Path


def create_backup(base_dir: Path, keep: int = 14) -> Path | None:
    db_path = base_dir / "instance" / "ums.db"
    if not db_path.exists():
        return None
    backup_dir = base_dir / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"ums-{datetime.now():%Y-%m-%d}.db"
    # Shu kun uchun bitta nusxa yetarli; keyingi ishga tushishlarda almashtiriladi.
    shutil.copy2(db_path, target)
    backups = sorted(backup_dir.glob("ums-*.db"), key=lambda item: item.stat().st_mtime, reverse=True)
    for old_backup in backups[keep:]:
        old_backup.unlink(missing_ok=True)
    return target
