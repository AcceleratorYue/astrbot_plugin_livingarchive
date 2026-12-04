"""Offline tests for backup/retention maintenance."""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.maintenance import MaintenanceService  # noqa: E402
from core.search import ArchiveSearch  # noqa: E402
from core.store import ArchiveStore  # noqa: E402
from core.text import dedup_hash  # noqa: E402


class FakeSearch:
    def __init__(self) -> None:
        self.invalidated = 0

    def invalidate_vectors(self) -> None:
        self.invalidated += 1


class FakeEmbedding:
    def __init__(self) -> None:
        self.kicked = 0

    def kick(self) -> None:
        self.kicked += 1


class FakePlugin:
    def __init__(self, root: Path) -> None:
        self.data_dir = root
        self.db_path = root / "archive.db"
        self.config = {
            "storage": {
                "backup_enabled": True,
                "backup_keep_days": 7,
                "retention_days": 1,
            },
            "capture": {"window_size": 4, "window_overlap": 1},
            "embedding": {"max_chars": 1000},
        }
        self.store = ArchiveStore(self.db_path)
        self.search = FakeSearch()
        self.embedding = FakeEmbedding()


def make_row(session: str, idx: int, ts: float, content: str) -> dict:
    mid = f"m-{session}-{idx}"
    return {
        "platform": "test",
        "session_id": session,
        "session_type": "group",
        "group_id": session.rsplit(":", 1)[-1],
        "message_id": mid,
        "turn_id": mid,
        "role": "user",
        "sender_id": "u1",
        "sender_name": "u1",
        "sender_identity": "u1",
        "content": content,
        "content_type": "text",
        "reply_to": "",
        "timestamp": ts,
        "captured_at": ts,
        "raw_json": None,
        "dedup_hash": dedup_hash("test", session, "user", mid, ts, content),
    }


async def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="livingarchive_maint_"))
    plugin = FakePlugin(root)
    await plugin.store.open()
    maintenance = MaintenanceService(plugin)

    now = time.time()
    old = now - 3 * 86400
    rows = [
        make_row("test:GroupMessage:1", 1, old, "旧消息一"),
        make_row("test:GroupMessage:1", 2, old + 10, "旧消息二"),
        make_row("test:GroupMessage:1", 3, now - 30, "新消息一"),
        make_row("test:GroupMessage:1", 4, now - 20, "新消息二"),
    ]
    await plugin.store.insert_messages(rows)
    await plugin.store.build_windows(
        ["test:GroupMessage:1"], window_size=4, overlap=1, max_chars=1000, partial=True
    )
    backup = await maintenance.backup_now(trigger="test")
    assert backup["ok"] and Path(backup["path"]).exists(), backup
    assert Path(backup["path"]).stat().st_size > 0

    result = await maintenance.prune_now(days=1, trigger="test")
    assert result["ok"] and result["deleted"] == 2, result
    remaining = await plugin.store.query_messages(session_id="test:GroupMessage:1", limit=10)
    assert remaining[1] == 2, remaining
    contents = [row["content"] for row in remaining[0]]
    assert "旧消息一" not in contents and "新消息一" in contents, contents
    assert plugin.search.invalidated >= 1

    # Backups older than the retention window are pruned.
    old_file = Path(backup["path"])
    old_time = time.time() - 10 * 86400
    import os
    os.utime(old_file, (old_time, old_time))
    pruned = maintenance._prune_backup_files()
    assert pruned == 1, pruned

    await plugin.store.close()
    print("MAINTENANCE_OK")


if __name__ == "__main__":
    asyncio.run(main())
