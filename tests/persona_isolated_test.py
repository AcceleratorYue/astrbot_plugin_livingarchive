"""Persona and isolated-session scope tests."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.access import LMPolicy  # noqa: E402
from core.search import ArchiveSearch  # noqa: E402
from core.store import ArchiveStore  # noqa: E402
from core.text import dedup_hash  # noqa: E402


class FakePolicy:
    def __init__(self, isolated=()) -> None:
        self.isolated = tuple(isolated)

    def get(self) -> LMPolicy:
        return LMPolicy(
            mode="global",
            isolated_sessions=self.isolated,
            use_persona_filtering=True,
        )

    def is_blacklisted(self, session_id: str, group_id: str = "") -> bool:
        return False

    def is_isolated(self, session_id: str) -> bool:
        return session_id in self.isolated

    def identity(self, platform: str, sender_id: str, sender_name: str = "") -> str:
        return sender_id


class FakePersonaManager:
    async def get_default_persona_v3(self, umo=None):
        return SimpleNamespace(name="default")


class FakeContext:
    conversation_manager = None
    persona_manager = FakePersonaManager()


class FakeEmbedding:
    enabled = False


class FakePlugin:
    def __init__(self, store: ArchiveStore, policy: FakePolicy) -> None:
        self.store = store
        self.policy = policy
        self.context = FakeContext()
        self.embedding = FakeEmbedding()
        self.config = {"search.max_chars": 3000, "search.context_before": 1, "search.context_after": 1}
        self.search = ArchiveSearch(self)


class FakeEvent:
    def __init__(self, session: str = "test:GroupMessage:1") -> None:
        self.unified_msg_origin = session

    def get_group_id(self):
        return self.unified_msg_origin.rsplit(":", 1)[-1]

    def get_platform_name(self):
        return "test"

    def get_sender_id(self):
        return "u1"

    def get_sender_name(self):
        return "u1"


def row(session: str, persona: str, content: str, ts: float) -> dict:
    mid = f"{session}-{persona}-{ts}"
    return {
        "platform": "test",
        "session_id": session,
        "session_type": "group",
        "group_id": session.rsplit(":", 1)[-1],
        "message_id": mid,
        "turn_id": mid,
        "role": "user",
        "persona_id": persona,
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
    root = Path(tempfile.mkdtemp(prefix="livingarchive_persona_"))
    store = ArchiveStore(root / "a.db")
    await store.open()
    now = time.time()
    await store.insert_messages(
        [
            row("test:GroupMessage:1", "default", "生日 默认人格", now),
            row("test:GroupMessage:1", "other", "生日 别人格", now + 1),
            row("test:GroupMessage:2", "default", "秘密 隔离群", now + 2),
        ]
    )
    plugin = FakePlugin(store, FakePolicy(isolated=("test:GroupMessage:2",)))
    response = await plugin.search.search(FakeEvent("test:GroupMessage:1"), "生日", limit=5)
    assert response.count == 1, response
    assert "默认人格" in response.text and "别人格" not in response.text, response.text
    assert response.scope == "global", response.scope

    # Current session is isolated: force session scope and do not leak g2.
    response = await plugin.search.search(FakeEvent("test:GroupMessage:2"), "秘密", limit=5)
    assert response.count == 1, response
    assert response.scope == "session", response.scope

    # Cross-session query from another session must exclude isolated g2.
    response = await plugin.search.search(FakeEvent("test:GroupMessage:1"), "秘密", limit=5)
    assert response.count == 0, response.text
    await store.close()
    print("PERSONA_ISOLATED_OK")


if __name__ == "__main__":
    asyncio.run(main())
