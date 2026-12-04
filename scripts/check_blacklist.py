"""Check whether blacklisted LivingMemory sessions have archive rows.

Usage:
    python scripts/check_blacklist.py [archive.db] [livingmemory_config.json]

Exit code 0 when the total is zero, 1 otherwise. Suitable for Task Scheduler.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.access import is_blacklisted  # noqa: E402


def main() -> int:
    default_db = ROOT.parent.parent / "plugin_data" / "astrbot_plugin_livingarchive" / "archive.db"
    db_path = Path(sys.argv[1]) if len(sys.argv) > 1 else default_db
    if len(sys.argv) > 2:
        config_path = Path(sys.argv[2])
    else:
        config_path = ROOT.parent.parent / "config" / "astrbot_plugin_livingmemory_config.json"

    if not db_path.exists():
        print(f"ARCHIVE_DB_MISSING {db_path}")
        return 2
    if not config_path.exists():
        print(f"LM_CONFIG_MISSING {config_path}")
        return 2

    with open(config_path, "r", encoding="utf-8-sig") as fh:
        config = json.load(fh)
    blacklist = [
        str(item).strip()
        for item in (config.get("filtering_settings", {}).get("group_blacklist") or [])
        if str(item).strip()
    ]

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT session_id, group_id, COUNT(*) AS n
        FROM archive_messages
        GROUP BY session_id, group_id
        """
    ).fetchall()
    conn.close()

    total = 0
    print(f"archive: {db_path}")
    print(f"config : {config_path}")
    for entry in blacklist:
        matched = [
            row
            for row in rows
            if is_blacklisted((entry,), str(row["session_id"]), str(row["group_id"] or ""))
        ]
        count = sum(int(row["n"]) for row in matched)
        total += count
        state = "OK" if count == 0 else "VIOLATION"
        print(f"{state} {entry}: {count} rows")
        for row in matched[:5]:
            print(f"    {row['session_id']} ({row['n']} rows)")
    print(f"TOTAL {total}")
    if total:
        print("BLACKLIST_VIOLATION")
        return 1
    print("BLACKLIST_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
