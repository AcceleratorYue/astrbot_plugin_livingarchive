"""Offline page-API smoke test using a Quart request context.

Builds a throw-away SQLite archive so the test does not depend on a local
deployment path; the page API only needs a handful of message rows.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from quart import Quart

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.access import LMPolicy  # noqa: E402
from core.page_api import ArchivePageApi  # noqa: E402
from core.store import ArchiveStore  # noqa: E402
from core.text import dedup_hash  # noqa: E402


class FakePolicy:
    def __init__(self) -> None:
        self.mode = "session"
        self.blacklist = ()

    def get(self) -> LMPolicy:
        return LMPolicy(mode="session")

    def is_blacklisted(self, session_id: str, group_id: str = "") -> bool:
        return False


class FakeMaintenance:
    def stats(self) -> dict:
        return {
            "backup_enabled": True,
            "backup_keep_days": 7,
            "retention_days": 0,
            "last_backup_at": 0,
            "last_prune_at": 0,
            "backups": [],
        }


class FakeEmbedding:
    model = "fake"
    dim = 1024


class FakePlugin:
    def __init__(self, store: ArchiveStore) -> None:
        self._initialized = True
        self.store = store
        self.policy = FakePolicy()
        self.maintenance = FakeMaintenance()
        self.embedding = FakeEmbedding()
        self.config = {"storage": {}}


def row(*, sid: str, role: str, sender: str, content: str, ts: float) -> dict[str, Any]:
    mid = f"m-{sid}-{role}-{int(ts * 1000)}"
    return {
        "platform": "test",
        "session_id": sid,
        "session_type": "group",
        "group_id": sid.rsplit(":", 1)[-1],
        "message_id": mid,
        "turn_id": mid,
        "role": role,
        "sender_id": sender,
        "sender_name": sender,
        "sender_identity": sender,
        "content": content,
        "content_type": "text",
        "reply_to": "",
        "timestamp": ts,
        "captured_at": ts,
        "raw_json": None,
        "dedup_hash": dedup_hash("test", sid, role, mid, ts, content),
    }


async def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="livingarchive_page_"))
    db = tmp / "archive.db"
    store = ArchiveStore(db)
    await store.open()

    base = time.time() - 1800
    rows = [
        row(sid="test:GroupMessage:100", role="user", sender="u1", content="今晚几点开会", ts=base),
        row(sid="test:GroupMessage:100", role="assistant", sender="bot", content="八点开始", ts=base + 1),
        row(sid="test:GroupMessage:200", role="user", sender="u2", content="档案页测试消息", ts=base + 2),
    ]
    await store.insert_messages(rows)

    plugin = FakePlugin(store)
    api = ArchivePageApi(plugin)
    app = Quart(__name__)

    async with app.test_request_context("/?limit=5"):
        stats = await api.stats()
        assert stats["status"] == "ok" and stats["data"]["messages"] > 0, stats
        sessions = await api.sessions()
        assert sessions["status"] == "ok" and sessions["data"]["items"], sessions
        messages = await api.messages()
        assert messages["status"] == "ok", messages
        items = messages["data"]["items"]
        assert items, messages
        first_id = items[0]["id"]

    async with app.test_request_context(f"/?id={first_id}&before=2&after=2"):
        detail = await api.detail()
        assert detail["status"] == "ok" and detail["data"]["target"]["id"] == first_id, detail

    async with app.test_request_context("/?limit=5"):
        exported = await api.export()
        assert exported["status"] == "ok" and exported["data"]["returned"] > 0, exported

    async with app.test_request_context(
        "/", json={"retention_days": 30, "backup_keep_days": 5, "backup_enabled": True}
    ):
        updated = await api.update_settings()
        assert updated["status"] == "ok", updated
        assert plugin.config["storage"]["retention_days"] == 30

    await store.close()
    print("PAGE_API_OK")


if __name__ == "__main__":
    asyncio.run(main())
