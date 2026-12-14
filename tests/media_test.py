"""Offline tests for local media persistence and retention."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ROOT))

from astrbot.core.message.components import Image, Plain  # noqa: E402

from core.media import MediaService  # noqa: E402
from core.store import ArchiveStore  # noqa: E402
from core.text import extract_message_content  # noqa: E402


class FakeEvent:
    def __init__(self, messages):
        self._messages = messages

    def get_messages(self):
        return self._messages


def make_media_plugin(root: Path):
    return SimpleNamespace(
        data_dir=root / "data",
        config={
            "capture": {
                "save_media": True,
                "media_dir": "media",
                "media_keep_days": 30,
                "media_max_file_mb": 50,
            }
        },
    )


async def test_media_roundtrip() -> None:
    root = Path(tempfile.mkdtemp(prefix="livingarchive_media_test_"))
    source = root / "source.jpg"
    source.write_bytes(b"fake-image-bytes")
    event = FakeEvent([Plain("看图"), Image.fromFileSystem(str(source))])
    service = MediaService(make_media_plugin(root))

    records, paths = await service.save_event_media(event)
    assert len(records) == 1
    assert records[0]["kind"] == "image"
    local = Path(records[0]["path"])
    assert local.exists()
    assert local.is_file()
    assert str(local).startswith(str(root / "data" / "media"))
    assert paths[1] == str(local)

    content = await extract_message_content(event, paths)
    assert "看图" in content
    assert str(local) in content

    # The same bytes are deduplicated and reuse the same local file.
    records2, paths2 = await service.save_event_media(event)
    assert len(records2) == 1
    assert paths2[1] == str(local)
    files = [p for p in (root / "data" / "media").rglob("*") if p.is_file()]
    assert len(files) == 1

    # Retention removes files whose mtime is older than keep_days.
    old = time.time() - 31 * 86400
    os.utime(local, (old, old))
    result = await service.prune()
    assert result["removed"] == 1
    assert not local.exists()


async def test_store_persists_media_json() -> None:
    root = Path(tempfile.mkdtemp(prefix="livingarchive_media_store_"))
    store = ArchiveStore(root / "archive.db")
    await store.open()
    try:
        rows = await store.insert_messages(
            [
                {
                    "platform": "test",
                    "session_id": "test:GroupMessage:1",
                    "session_type": "group",
                    "group_id": "1",
                    "message_id": "m1",
                    "turn_id": "t1",
                    "role": "user",
                    "sender_id": "u1",
                    "sender_name": "u1",
                    "sender_identity": "u1",
                    "content": "[图片: /tmp/a.jpg]",
                    "content_type": "image",
                    "reply_to": "",
                    "timestamp": time.time(),
                    "captured_at": time.time(),
                    "raw_json": None,
                    "media_json": '[{"kind":"image","path":"/tmp/a.jpg"}]',
                    "dedup_hash": "media-store-test",
                }
            ]
        )
        assert len(rows) == 1
        row = (
            await (
                await store.connection.execute(
                    "SELECT media_json FROM archive_messages WHERE id = ?", (rows[0],)
                )
            ).fetchone()
        )
        assert "a.jpg" in row["media_json"]
    finally:
        await store.close()


async def test_migration_adds_media_json() -> None:
    root = Path(tempfile.mkdtemp(prefix="livingarchive_media_migration_"))
    db = root / "archive.db"
    con = sqlite3.connect(db)
    con.execute(
        """
        CREATE TABLE archive_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL,
            session_type TEXT NOT NULL DEFAULT '',
            group_id TEXT NOT NULL DEFAULT '',
            message_id TEXT NOT NULL DEFAULT '',
            turn_id TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL,
            sender_id TEXT NOT NULL DEFAULT '',
            sender_name TEXT NOT NULL DEFAULT '',
            sender_identity TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            content_type TEXT NOT NULL DEFAULT 'text',
            reply_to TEXT NOT NULL DEFAULT '',
            timestamp REAL NOT NULL,
            captured_at REAL NOT NULL,
            raw_json BLOB,
            dedup_hash TEXT NOT NULL UNIQUE
        )
        """
    )
    con.execute("PRAGMA user_version = 2")
    con.commit()
    con.close()

    store = ArchiveStore(db)
    await store.open()
    try:
        row = (
            await (
                await store.connection.execute("PRAGMA table_info(archive_messages)")
            ).fetchall()
        )
        columns = {str(item["name"]) for item in row}
        assert "media_json" in columns
        version = (await (await store.connection.execute("PRAGMA user_version")).fetchone())[0]
        assert int(version) == ArchiveStore.SCHEMA_VERSION
    finally:
        await store.close()


async def main() -> None:
    await test_media_roundtrip()
    await test_store_persists_media_json()
    await test_migration_adds_media_json()
    print("MEDIA_OK")


if __name__ == "__main__":
    asyncio.run(main())
