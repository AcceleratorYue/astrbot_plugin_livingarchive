"""CLI: import a record_group_chat journal.jsonl into LivingArchive.

Examples:
    python scripts/import_journal.py "群聊记录/751966140/journal.jsonl" 751966140 \
        --db "/path/to/plugin_data/astrbot_plugin_livingarchive/archive.db"
    python scripts/import_journal.py ... 751966140 --apply --limit 5000
    python scripts/import_journal.py ... 751966140 --apply --build-windows

Without --apply this only reports how many entries would be imported.
Blacklisted LivingMemory sessions are refused.

Path defaults come from environment variables so the script is portable:
``LIVINGARCHIVE_DB`` for archive.db and ``LIVINGMEMORY_CONFIG`` for the
LivingMemory config used to read the group blacklist.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.importer import import_journal  # noqa: E402
from core.store import ArchiveStore  # noqa: E402


def load_blacklist(config_path: Path) -> tuple[str, ...]:
    try:
        with open(config_path, "r", encoding="utf-8-sig") as fh:
            config = json.load(fh)
        return tuple(
            str(item).strip()
            for item in (config.get("filtering_settings", {}).get("group_blacklist") or [])
            if str(item).strip()
        )
    except Exception:
        return ()


async def main_async(args: argparse.Namespace) -> int:
    archive_db = Path(args.db).resolve()
    if not archive_db.exists():
        print(f"ARCHIVE_DB_MISSING {archive_db}")
        return 2
    config_path = Path(args.config) if args.config else None
    blacklist = load_blacklist(config_path) if config_path and config_path.exists() else ()
    store = ArchiveStore(archive_db)
    await store.open()
    try:
        result = await import_journal(
            store,
            args.journal,
            group_id=args.group_id,
            blacklist=blacklist,
            limit=max(0, args.limit),
            apply=args.apply,
        )
        print(result)
        if result.get("ok") and result.get("session_id") and args.apply and args.build_windows:
            created = await store.build_windows(
                [result["session_id"]],
                window_size=8,
                overlap=2,
                max_chars=2000,
                partial=True,
            )
            print(f"windows extended: {len(created)} (embedding queued on next plugin load)")
        if result.get("ok") and result.get("session_id"):
            rows = await store.query_messages(
                session_id=result["session_id"], limit=1
            )
            print(f"session rows: {rows[1]}")
    finally:
        await store.close()
    return 0 if result.get("ok") else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("journal", help="path to journal.jsonl")
    parser.add_argument("group_id", help="group id, e.g. 751966140")
    parser.add_argument(
        "--db",
        default=os.environ.get("LIVINGARCHIVE_DB", ""),
        help="archive.db path (default: env LIVINGARCHIVE_DB)",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("LIVINGMEMORY_CONFIG", ""),
        help="LivingMemory config json for blacklist (default: env LIVINGMEMORY_CONFIG)",
    )
    parser.add_argument("--limit", type=int, default=0, help="0 = all")
    parser.add_argument("--apply", action="store_true", help="actually write")
    parser.add_argument("--build-windows", action="store_true", help="extend windows after import")
    args = parser.parse_args()
    if not args.db:
        parser.error("--db is required (or set LIVINGARCHIVE_DB)")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
