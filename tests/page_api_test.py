"""Offline page-API smoke test using a Quart request context."""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

from quart import Quart

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.access import LMPolicy  # noqa: E402
from core.page_api import ArchivePageApi  # noqa: E402
from core.store import ArchiveStore  # noqa: E402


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


async def main() -> None:
    src = Path(
        r"D:/QQbot/astrbot/data/plugin_data/astrbot_plugin_livingarchive/archive.db"
    )
    tmp = Path(tempfile.mkdtemp(prefix="livingarchive_page_"))
    db = tmp / "archive.db"
    shutil.copy2(src, db)
    store = ArchiveStore(db)
    await store.open()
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
