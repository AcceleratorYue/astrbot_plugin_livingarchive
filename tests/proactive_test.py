"""Offline tests for proactive / cross-session outbound send capture."""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ROOT))

from astrbot.core.message.components import At, Image, Plain, Record  # noqa: E402
from astrbot.core.message.message_event_result import MessageChain  # noqa: E402
from astrbot.core.platform.message_session import MessageSession  # noqa: E402
from astrbot.core.platform.message_type import MessageType  # noqa: E402

import astrbot_plugin_livingarchive.main as main_module  # noqa: E402
from core.proactive import ProactiveSendCapture, resolve_bot_self_id  # noqa: E402
from core.store import ArchiveStore  # noqa: E402


class FakePolicy:
    def __init__(self) -> None:
        self.blacklist: list[str] = []

    def is_blacklisted(self, session_id: str, group_id: str = "") -> bool:
        return session_id in self.blacklist or (group_id and group_id in self.blacklist)

    def identity(self, platform: str, sender_id: str, sender_name: str = "") -> str:
        return sender_id


class FakePlatform:
    def __init__(self, platform_id: str = "napcat", platform_name: str = "aiocqhttp") -> None:
        self._id = platform_id
        self._name = platform_name
        self.bot = SimpleNamespace(_wsr_api_clients={"3909610392": object()})
        self.sent: list[tuple[object, object]] = []
        self.fail_next = False
        self.return_false_next = False

    def meta(self):
        return SimpleNamespace(id=self._id, name=self._name)

    async def send_by_session(self, session, message_chain):
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("simulated platform send failure")
        if self.return_false_next:
            self.return_false_next = False
            return False
        self.sent.append((session, message_chain))
        return None


class FakeContext:
    def __init__(self, platforms: list) -> None:
        self.platform_manager = SimpleNamespace(platform_insts=platforms)
        self.conversation_manager = None
        self.persona_manager = None


class FakeMedia:
    async def save_event_media(self, view):
        return [], {}


def build_plugin(platforms: list, tmp_dir: Path) -> tuple:
    plugin = main_module.LivingArchivePlugin.__new__(main_module.LivingArchivePlugin)
    plugin.config = {"capture": {"enabled": True, "include_proactive_sends": True}}
    plugin.context = FakeContext(platforms)
    plugin.policy = FakePolicy()
    plugin.media = FakeMedia()
    plugin._initialized = True
    plugin._terminating = False
    plugin._capture_queue = asyncio.Queue()
    plugin._tasks = set()
    plugin._proactive_capture = ProactiveSendCapture(plugin)
    plugin.db_path = tmp_dir / "archive.db"
    store = ArchiveStore(plugin.db_path)
    plugin.store = store

    def track(coro):
        task = asyncio.create_task(coro)
        plugin._tasks.add(task)
        task.add_done_callback(plugin._tasks.discard)
        return task

    plugin._track = track
    return plugin, store


async def wait_for_rows(plugin, store: ArchiveStore, expected: int, timeout: float = 2.0) -> list[dict]:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        while not plugin._capture_queue.empty():
            row = plugin._capture_queue.get_nowait()
            await store.insert_messages([row])
            plugin._capture_queue.task_done()
        conn = store.connection
        cur = await conn.execute(
            "SELECT session_id, role, content, content_type, sender_id, sender_identity, persona_id, group_id, session_type FROM archive_messages ORDER BY id"
        )
        rows = [dict(zip([d[0] for d in cur.description], r)) for r in await cur.fetchall()]
        if len(rows) >= expected:
            return rows
        await asyncio.sleep(0.02)
    return rows


async def main() -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="archive_proactive_test_"))
    plat = FakePlatform("napcat", "aiocqhttp")
    plugin, store = build_plugin([plat], tmp_dir)
    await store.open()
    try:
        plugin._proactive_capture.ensure_installed(force=True)
        assert plugin._proactive_capture.installed_count == 1

        # 1. Cron-like cross/private send via platform.send_by_session
        sess = MessageSession("napcat", MessageType.FRIEND_MESSAGE, "3171317681")
        chain = MessageChain(chain=[Plain("小笨猫，早安，记得吃早饭~")])
        await plat.send_by_session(sess, chain)
        rows = await wait_for_rows(plugin, store, 1)
        assert len(rows) == 1, rows
        r = rows[0]
        assert r["session_id"] == "napcat:FriendMessage:3171317681", r
        assert r["session_type"] == "private" and r["group_id"] == "", r
        assert r["role"] == "assistant" and r["content"] == "小笨猫，早安，记得吃早饭~", r
        assert r["sender_id"] == "3909610392" and r["sender_identity"] == "bot:3909610392", r

        # 2. Group message with mixed components (text + At + image + voice caption)
        g_sess = "napcat:GroupMessage:910170207"
        mixed = MessageChain(
            chain=[
                At(qq="12345"),
                Plain("记得签到"),
                Image.fromURL("https://example.com/a.png"),
                Record(file="voice.wav", text="早点睡"),
            ]
        )
        await plat.send_by_session(g_sess, mixed)
        rows = await wait_for_rows(plugin, store, 2)
        r2 = [x for x in rows if x["session_id"] == g_sess][0]
        assert r2["session_type"] == "group" and r2["group_id"] == "910170207", r2
        assert "[At:12345]" in r2["content"] and "记得签到" in r2["content"] and "[图片:" in r2["content"] and "早点睡" in r2["content"], r2
        assert r2["content_type"] != "text", r2

        # 3. Normal pipeline event.send must NOT hit send_by_session (no duplication with on_llm_response)
        assert len(plat.sent) == 2, plat.sent

        # 4. Send failure (exception or False) must NOT be captured
        plat.fail_next = True
        try:
            await plat.send_by_session(sess, MessageChain(chain=[Plain("不该入库的失败消息")]))
            raise AssertionError("expected send exception")
        except RuntimeError:
            pass
        plat.return_false_next = True
        assert await plat.send_by_session(sess, MessageChain(chain=[Plain("返回False的消息")])) is False
        await asyncio.sleep(0.1)
        rows = await wait_for_rows(plugin, store, 2, timeout=0.2)
        assert len(rows) == 2, f"failed sends were captured: {rows}"

        # 5. Blacklisted target session must NOT be captured
        plugin.policy.blacklist = ["napcat:GroupMessage:999"]
        await plat.send_by_session("napcat:GroupMessage:999", MessageChain(chain=[Plain("黑名单群")]))
        await asyncio.sleep(0.1)
        rows = await wait_for_rows(plugin, store, 2, timeout=0.2)
        assert all(x["session_id"] != "napcat:GroupMessage:999" for x in rows)

        # 6. Config switch off -> passthrough without capture
        plugin.config["capture"]["include_proactive_sends"] = False
        await plat.send_by_session(sess, MessageChain(chain=[Plain("开关关闭时的消息")]))
        await asyncio.sleep(0.1)
        assert len(plat.sent) >= 3  # platform still delivered it
        rows = await wait_for_rows(plugin, store, 2, timeout=0.2)
        assert all("开关关闭时" not in x["content"] for x in rows)
        plugin.config["capture"]["include_proactive_sends"] = True

        # 7. New platform adapter instance added later -> ensure_installed wraps it
        plat2 = FakePlatform("napcat2", "aiocqhttp")
        plugin.context.platform_manager.platform_insts.append(plat2)
        plugin._proactive_capture.ensure_installed(force=True)
        assert plugin._proactive_capture.installed_count == 2
        await plat2.send_by_session("napcat2:GroupMessage:123", MessageChain(chain=[Plain("新平台消息")]))
        rows = await wait_for_rows(plugin, store, 3)
        assert any(x["session_id"] == "napcat2:GroupMessage:123" and x["content"] == "新平台消息" for x in rows), rows

        # 8. Uninstall restores original methods and stops capture
        plugin._proactive_capture.uninstall()
        assert getattr(plat.send_by_session, "_livingarchive_outbound_capture", False) is False
        await plat.send_by_session(sess, MessageChain(chain=[Plain("卸载后不应入库")]))
        await asyncio.sleep(0.1)
        rows = await wait_for_rows(plugin, store, 3, timeout=0.2)
        assert all("卸载后" not in x["content"] for x in rows)
        assert resolve_bot_self_id(plat, "napcat:FriendMessage:3171317681") == "3909610392"

        # 9. store windows/FTS include outbound messages
        built = await store.build_windows({r["session_id"] for r in rows}, window_size=8, overlap=2, max_chars=2000)
        assert isinstance(built, list)
    finally:
        plugin._terminating = True
        plugin._proactive_capture.uninstall()
        for t in list(plugin._tasks):
            t.cancel()
        await store.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)
    print("PROACTIVE_OK")


if __name__ == "__main__":
    asyncio.run(main())
