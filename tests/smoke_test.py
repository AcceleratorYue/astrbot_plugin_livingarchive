"""Offline smoke tests for LivingArchive storage/retrieval.

Run from the plugin directory with the host AstrBot Python:
    python tests/smoke_test.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.access import LMPolicy  # noqa: E402
from core.search import ArchiveSearch  # noqa: E402
from core.store import ArchiveStore  # noqa: E402
from core.text import dedup_hash  # noqa: E402


class FakePolicy:
    def __init__(self, mode: str = "session", blacklist: tuple[str, ...] = ()) -> None:
        self.mode = mode
        self.blacklist = blacklist
        self.ignore_platform = False

    def get(self) -> LMPolicy:
        return LMPolicy(mode=self.mode, blacklist=self.blacklist)

    def identity(self, platform: str, sender_id: str, sender_name: str = "") -> str:
        return sender_id or sender_name

    def is_blacklisted(self, session_id: str, group_id: str = "") -> bool:
        blocked = {x.casefold() for x in self.blacklist}
        return (
            session_id.casefold() in blocked
            or group_id.casefold() in blocked
            or any(session_id.casefold().endswith(":" + x) for x in blocked)
        )


class FakeEmbedding:
    enabled = True
    model = "fake"
    dim = 2

    async def embed_query(self, text: str) -> np.ndarray:
        return np.asarray([1.0, 0.0], dtype=np.float32)


class FakeEvent:
    def __init__(self, session: str, sender: str, group_id: str = "") -> None:
        self.unified_msg_origin = session
        self._sender = sender
        self._group_id = group_id

    def get_group_id(self) -> str:
        return self._group_id

    def get_platform_name(self) -> str:
        return "test"

    def get_sender_id(self) -> str:
        return self._sender

    def get_sender_name(self) -> str:
        return self._sender


class FakePlugin:
    def __init__(self, store: ArchiveStore, policy: FakePolicy) -> None:
        self.config: dict[str, Any] = {
            "search.bm25_candidates": 50,
            "search.vector_candidates": 20,
            "search.context_before": 2,
            "search.context_after": 2,
            "search.max_chars": 3000,
        }
        self.store = store
        self.policy = policy
        self.embedding = FakeEmbedding()
        self.search = ArchiveSearch(self)


def row(
    *,
    sid: str,
    role: str,
    sender: str,
    content: str,
    ts: float,
    platform: str = "test",
    group: str = "",
) -> dict[str, Any]:
    mid = f"m-{abs(hash((sid, role, sender, content, ts)))}"
    return {
        "platform": platform,
        "session_id": sid,
        "session_type": "group" if group else "private",
        "group_id": group,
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
        "dedup_hash": dedup_hash(platform, sid, role, mid, ts, content),
    }


async def main() -> None:
    tmp = tempfile.mkdtemp(prefix="livingarchive_test_")
    db = Path(tmp) / "archive.db"
    store = ArchiveStore(db)
    await store.open()
    policy = FakePolicy("session", ())
    plugin = FakePlugin(store, policy)

    base = time.time() - 3600
    g1 = "test:GroupMessage:100"
    g2 = "test:GroupMessage:200"
    p1 = "test:FriendMessage:u1"
    p2 = "test:FriendMessage:u2"
    rows = [
        row(sid=g1, role="user", sender="u1", content="鲸鲸的生日是10月17日，记住了吗", ts=base, group="100"),
        row(sid=g1, role="assistant", sender="bot", content="记住了，我的生日是10月17日", ts=base + 1, group="100"),
        row(sid=g1, role="user", sender="u2", content="明天群里聊Fenger最早说的话", ts=base + 2, group="100"),
        row(sid=g2, role="user", sender="u1", content="这是 u1 在另一个群的私事，生日那天很开心", ts=base + 3, group="200"),
        row(sid=g2, role="assistant", sender="bot", content="我记得你生日那天很开心", ts=base + 4, group="200"),
        row(sid=g2, role="user", sender="u2", content="u2 在另一个群的秘密，不该被 u1 看到", ts=base + 5, group="200"),
        row(sid=p1, role="user", sender="u1", content="私聊：我最喜欢的饮料是柚子茶", ts=base + 6),
        row(sid=p1, role="assistant", sender="bot", content="好，我记住柚子茶了", ts=base + 7),
    ]
    inserted = await store.insert_messages(rows)
    assert len(inserted) == len(rows), (len(inserted), len(rows))
    assert (await store.insert_messages(rows)) == [], "dedup failed"

    windows = await store.build_windows(
        [g1, g2, p1], window_size=4, overlap=1, max_chars=2000, partial=True
    )
    assert windows, "no windows created"
    # Give every window a deterministic vector pointing at [1, 0].
    vec = np.asarray([1.0, 0.0], dtype=np.float32).tobytes()
    for wid in windows:
        await store.set_window_embedding(wid, embedding=vec, model="fake", dim=2)

    # 1) Chinese BM25
    hits = await store.search_fts("生日", 20)
    contents = [h["content"] for h in hits]
    assert any("10月17日" in c for c in contents), contents

    # 2) session scope: only current session
    ev_g1 = FakeEvent(g1, "u1", "100")
    resp = await plugin.search.search(ev_g1, "生日", limit=5)
    assert resp.count > 0, resp
    assert all(item["session_id"] == g1 for item in resp.results), resp.results

    # 3) user scope: u1 sees own + bot across sessions; not u2's private/group lines
    policy.mode = "user"
    resp = await plugin.search.search(ev_g1, "生日", limit=10)
    assert resp.count > 0
    contents = " ".join(item["content"] for item in resp.results)
    assert "u2 在另一个群" not in contents, contents
    assert "u1 在另一个群" in contents or "柚子茶" in contents, contents

    # 4) global: u2's line is visible
    policy.mode = "global"
    resp = await plugin.search.search(ev_g1, "秘密", limit=10)
    assert any("u2 在另一个群" in item["content"] for item in resp.results), resp.results

    # 5) blacklist: g2 excluded even in global; current blacklisted session returns empty
    policy.blacklist = (g2,)
    resp = await plugin.search.search(ev_g1, "秘密", limit=10)
    assert all(item["session_id"] != g2 for item in resp.results), resp.results
    ev_g2 = FakeEvent(g2, "u2", "200")
    resp = await plugin.search.search(ev_g2, "秘密", limit=10)
    assert resp.error and "blacklist" in resp.error, resp

    # 6) context read
    first = (await store.search_fts("生日", 1))[0]
    policy.mode = "session"
    policy.blacklist = ()
    read = await plugin.search.read(ev_g1, int(first["id"]), before=2, after=2)
    assert read.count == 1 and read.text, read

    await store.close()
    print("SMOKE_OK")


if __name__ == "__main__":
    asyncio.run(main())
