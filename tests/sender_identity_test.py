"""Sender identity tests: account ids are canonical, nicknames are aliases."""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.sender import parse_identifier, sender_label  # noqa: E402
from core.store import ArchiveStore  # noqa: E402
from core.text import dedup_hash  # noqa: E402


def row(
    *,
    mid: str,
    sender_id: str,
    sender_name: str,
    content: str,
    ts: float,
    session_id: str = "test:GroupMessage:100",
    role: str = "user",
    identity: str | None = None,
) -> dict:
    identity_value = identity if identity is not None else sender_id
    return {
        "platform": "test",
        "session_id": session_id,
        "session_type": "group",
        "group_id": "100",
        "message_id": mid,
        "turn_id": mid,
        "role": role,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "sender_identity": identity_value,
        "content": content,
        "content_type": "text",
        "reply_to": "",
        "timestamp": ts,
        "captured_at": ts,
        "raw_json": None,
        "dedup_hash": dedup_hash("test", session_id, role, mid, ts, content, sender_id),
    }


async def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="livingarchive_sender_"))
    db = tmp / "archive.db"
    store = ArchiveStore(db)
    await store.open()

    base = time.time() - 3600
    rows = [
        # Account 10001 used nickname 阿明, then renamed to 小明.
        row(mid="m1", sender_id="10001", sender_name="阿明", content="阿明的第一句话", ts=base),
        # Account 10002 shares the nickname 阿明 at the same time.
        row(mid="m2", sender_id="10002", sender_name="阿明", content="另一个阿明的发言", ts=base + 1),
        # 10001 renamed: later messages must merge into the same identity.
        row(mid="m3", sender_id="10001", sender_name="小明", content="改昵称后的发言", ts=base + 2),
        # Bot row and a legacy importer row without an account id.
        row(
            mid="m4",
            sender_id="999",
            sender_name="Bot",
            content="bot 回复",
            ts=base + 3,
            role="assistant",
            identity="bot:999",
        ),
        row(mid="m5", sender_id="", sender_name="旧昵称", content="历史导入消息", ts=base + 4),
    ]
    inserted = await store.insert_messages(rows)
    assert len(inserted) == len(rows), (len(inserted), len(rows))

    # --- registry contents -------------------------------------------------
    senders = {item["sender_id"]: item for item in await store.sender_directory(limit=50)}
    assert set(senders) == {"10001", "10002"}, senders.keys()
    assert senders["10001"]["display_name"] == "小明", senders["10001"]
    assert set(senders["10001"]["names"]) == {"阿明", "小明"}, senders["10001"]
    assert senders["10001"]["message_count"] == 2
    assert senders["10002"]["message_count"] == 1
    assert all(not item["is_bot"] for item in senders.values())

    # --- resolution by id / nickname / renamed nickname --------------------
    by_id = await store.resolve_sender("10001")
    assert by_id.matched_by == "id" and by_id.ids == ["10001"] and not by_id.ambiguous
    assert by_id.refs[0].label == "小明（QQ:10001）", by_id.refs[0].label

    by_name = await store.resolve_sender("阿明")
    assert by_name.ambiguous and set(by_name.ids) == {"10001", "10002"}, by_name.to_dict()

    by_old_alias = await store.resolve_sender("阿明")
    assert "10001" in by_old_alias.ids

    # --- filters merge nickname history, split same-nickname accounts ------
    rows_new_name, total_new = await store.query_messages(sender="小明")
    assert total_new == 2, total_new  # both 阿明-era and 小明-era messages of 10001
    assert {str(item["content"]) for item in rows_new_name} == {"阿明的第一句话", "改昵称后的发言"}

    rows_same_name, total_same = await store.query_messages(sender="阿明")
    assert total_same == 3, total_same  # 10001(阿明) + 10002(阿明) + 10001? no: 10001 has one 阿明 message
    assert len({str(item["sender_id"]) for item in rows_same_name}) == 2

    _, total_id = await store.query_messages(sender="10001")
    assert total_id == 2, total_id

    ranged = await store.range_messages(
        session_id="test:GroupMessage:100", sender="小明"
    )
    assert len(ranged) == 2, len(ranged)

    # --- identity history --------------------------------------------------
    history = await store.sender_history("阿明")
    assert history["ambiguous"] is True
    assert len({item["sender_id"] for item in history["history"]}) == 2

    # --- migration backfill (user_version 3 -> 4) --------------------------
    await store.close()
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM archive_senders")
    conn.execute("DELETE FROM archive_sender_names")
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()

    store = ArchiveStore(db)
    await store.open()
    senders_rebuilt = {
        item["sender_id"]: item for item in await store.sender_directory(limit=50)
    }
    assert senders_rebuilt["10001"]["message_count"] == 2, senders_rebuilt
    assert set(senders_rebuilt["10001"]["names"]) == {"阿明", "小明"}

    # --- retention refresh keeps counts consistent -------------------------
    await store.delete_older_than(base + 1.5)
    after_prune = {
        item["sender_id"]: item for item in await store.sender_directory(limit=50)
    }
    assert "10001" in after_prune and "10002" not in after_prune, after_prune.keys()
    assert after_prune["10001"]["message_count"] == 1

    await store.close()

    # --- pure helpers ------------------------------------------------------
    assert sender_label("小明", "10001") == "小明（QQ:10001）"
    assert sender_label("", "10001") == "QQ:10001"
    assert sender_label("小明", "") == "小明"
    assert sender_label("Bot", "bot:999", is_bot=True) == "Bot（QQ:999）"
    assert parse_identifier("10001") == ("", "10001")
    assert parse_identifier("aiocqhttp:10001") == ("aiocqhttp", "10001")
    assert parse_identifier("小明") is None

    print("SENDER_IDENTITY_OK")


if __name__ == "__main__":
    asyncio.run(main())
