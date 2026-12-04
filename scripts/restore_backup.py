"""Offline restore for a LivingArchive SQLite backup.

Stop AstrBot (or at least disable the LivingArchive plugin) before --apply.
Dry-run is the default: it validates the backup and target without writing.

Usage:
    LIVINGARCHIVE_DB=/path/to/archive.db python scripts/restore_backup.py backups/archive_backup_xxx.db
    python scripts/restore_backup.py backups/archive_backup_xxx.db --db /path/to/archive.db --apply

``--db`` falls back to the ``LIVINGARCHIVE_DB`` environment variable when set.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Portable default: point LIVINGARCHIVE_DB at the deployed archive.db.
DEFAULT_DB = Path(os.environ.get("LIVINGARCHIVE_DB", ""))


def check_db(path: Path) -> tuple[bool, str]:
    if not path.exists():
        return False, "file does not exist"
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or str(integrity[0]).lower() != "ok":
                return False, f"integrity_check failed: {integrity}"
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            required = {"archive_messages", "archive_windows", "archive_sessions"}
            missing = required - tables
            if missing:
                return False, f"missing tables: {sorted(missing)}"
            count = conn.execute("SELECT COUNT(*) FROM archive_messages").fetchone()[0]
            return True, f"ok; messages={count}"
        finally:
            conn.close()
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("backup", help="backup .db path")
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB) if str(DEFAULT_DB) not in ("", ".") else "",
        help="target archive.db path (default: env LIVINGARCHIVE_DB)",
    )
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.db:
        parser.error("--db is required (or set LIVINGARCHIVE_DB)")

    backup = Path(args.backup).resolve()
    target = Path(args.db).resolve()
    ok, message = check_db(backup)
    print(f"backup: {backup}")
    print(f"check : {message}")
    if not ok:
        print("RESTORE_REJECTED")
        return 1
    if not args.apply:
        print("DRY_RUN (add --apply to restore; stop AstrBot first)")
        return 0

    if target.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safety = target.with_name(target.name + f".pre_restore_{stamp}")
        shutil.copy2(target, safety)
        print(f"safety backup: {safety}")

    # Plugin must be stopped; copy the main DB and drop stale WAL/SHM files.
    shutil.copy2(backup, target)
    for suffix in ("-wal", "-shm"):
        stale = Path(str(target) + suffix)
        if stale.exists():
            stale.unlink()
    ok, message = check_db(target)
    print(f"restored: {message}")
    print("RESTORE_OK" if ok else "RESTORE_FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
