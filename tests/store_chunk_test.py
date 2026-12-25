"""Regression test: get_windows / get_messages work beyond SQLite 32,766 variable limit."""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.store import ArchiveStore  # noqa: E402


async def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="archive_chunk_test_"))
    db = tmp / "archive.db"
    store = ArchiveStore(db)
    await store.open()
    try:
        conn = store.connection
        batch = [
            (f"napcat:GroupMessage:{i % 5}", i * 2, i * 2, 1700000000.0 + i, 1700000000.0 + i, f"测试窗口 {i}")
            for i in range(33_200)
        ]
        await conn.executemany(
            "INSERT INTO archive_windows (session_id, start_msg_id, end_msg_id, start_ts, end_ts, window_text) VALUES (?, ?, ?, ?, ?, ?)",
            batch,
        )
        await conn.commit()

        all_ids = list(range(1, 33_201))
        # Reverse order on purpose: original behavior is ascending ORDER BY id.
        got = await store.get_windows(reversed(all_ids))
        assert len(got) == len(all_ids), len(got)
        assert [int(r["id"]) for r in got] == all_ids, "ids must be sorted ascending without duplicates"

        # get_messages with >32,766 placeholders (even nonexistent IDs exercise variable count)
        many_ids = list(range(1, 33_201))
        msgs = await store.get_messages(many_ids)
        assert isinstance(msgs, list) and len(msgs) <= len(all_ids)
    finally:
        await store.close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("STORE_CHUNK_OK")


if __name__ == "__main__":
    asyncio.run(main())
