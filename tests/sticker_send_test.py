"""Offline tests for Bot sticker / meme capture (event.send + _OneBotSticker base64)."""

from __future__ import annotations

import asyncio
import base64
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ROOT))

from astrbot.api.platform import MessageType  # noqa: E402
from astrbot.core.message.components import (  # type: ignore  # noqa: E402
    BaseMessageComponent,
    ComponentType,
    Face,
    Json,
    Plain,
)
from astrbot.core.message.message_event_result import MessageChain  # noqa: E402

import astrbot_plugin_livingarchive.main as main_module  # noqa: E402
from core.media import MediaService  # noqa: E402
from core.store import ArchiveStore  # noqa: E402
from core.text import component_type, extract_message_content  # noqa: E402

# 1x1 transparent GIF89a
TINY_GIF = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
)


class _OneBotSticker(BaseMessageComponent):
    type: ComponentType = ComponentType.Image
    file: str
    sub_type: int = 1
    summary: str = "[动画表情]"


class FakePolicy:
    def __init__(self) -> None:
        self.blacklist: list[str] = []

    def is_blacklisted(self, session_id: str, group_id: str = "") -> bool:
        return session_id in self.blacklist

    def identity(self, platform: str, sender_id: str, sender_name: str = "") -> str:
        return sender_id


class FakePipelineEvent:
    def __init__(self, umo: str = "test:GroupMessage:100", sender: str = "u1") -> None:
        self.unified_msg_origin = umo
        self._sender = sender
        self.message_obj = SimpleNamespace(
            message_id=f"m-{time.time_ns()}-{id(self)}",
            timestamp=time.time(),
            raw_message={},
            sender=SimpleNamespace(user_id=sender, nickname=sender),
            self_id="3909610392",
        )
        self._extras: dict = {}
        self.sent: list = []
        self.fail_send = False

    async def send(self, message):
        if self.fail_send:
            raise RuntimeError("simulated send error")
        self.sent.append(message)
        return None

    def get_messages(self):
        return list(self.message_obj.message) if isinstance(self.message_obj.message, list) else []

    def get_message_type(self):
        return MessageType.GROUP_MESSAGE

    def get_group_id(self):
        return self.unified_msg_origin.rsplit(":", 1)[-1]

    def get_platform_name(self):
        return "aiocqhttp"

    def get_platform_id(self):
        return "napcat"

    def get_sender_id(self):
        return self._sender

    def get_sender_name(self):
        return self._sender

    def get_self_id(self):
        return "3909610392"

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value


def build_plugin(tmp: Path, store: ArchiveStore):
    plugin = main_module.LivingArchivePlugin.__new__(main_module.LivingArchivePlugin)
    plugin.config = {
        "capture": {
            "enabled": True,
            "include_proactive_sends": True,
            "assistant_source": "sent",
            "save_media": True,
            "media_dir": "media",
            "window_size": 8,
            "window_overlap": 2,
        }
    }
    plugin.data_dir = tmp
    plugin.context = SimpleNamespace(conversation_manager=None, persona_manager=None)
    plugin.policy = FakePolicy()
    plugin.store = store
    plugin.media = MediaService(plugin)
    plugin._initialized = True
    plugin._terminating = False
    plugin._capture_queue = asyncio.Queue()
    plugin._tasks = set()
    from core.proactive import ProactiveSendCapture

    plugin._proactive_capture = ProactiveSendCapture(plugin)

    def track(coro):
        task = asyncio.create_task(coro)
        plugin._tasks.add(task)
        task.add_done_callback(plugin._tasks.discard)
        return task

    plugin._track = track
    return plugin


async def drain(plugin, store) -> None:
    deadline = asyncio.get_event_loop().time() + 2
    while asyncio.get_event_loop().time() < deadline:
        while not plugin._capture_queue.empty():
            row = plugin._capture_queue.get_nowait()
            await store.insert_messages([row])
            plugin._capture_queue.task_done()
        for t in list(plugin._tasks):
            if not t.done():
                break
        else:
            break
        await asyncio.sleep(0.01)
    while not plugin._capture_queue.empty():
        row = plugin._capture_queue.get_nowait()
        await store.insert_messages([row])
        plugin._capture_queue.task_done()


async def assistant_rows(store) -> list:
    cur = await store.connection.execute(
        "SELECT id, session_id, content, content_type, media_json, turn_id FROM archive_messages WHERE role='assistant' ORDER BY id"
    )
    return [dict(r) for r in await cur.fetchall()]


async def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="archive_sticker_test_"))
    store = ArchiveStore(tmp / "archive.db")
    await store.open()
    try:
        plugin = build_plugin(tmp, store)
        main_module.set_active_plugin(plugin)
        cap_filter = main_module.ArchiveCaptureFilter(False)

        # 1. Pure base64 _OneBotSticker extraction + media persistence
        sticker_b64 = "base64://" + base64.b64encode(TINY_GIF).decode()
        st_comp = _OneBotSticker(file=sticker_b64)
        from core.proactive import ChainMessageView

        view = ChainMessageView([st_comp])
        records, paths = await plugin.media.save_event_media(view)
        content = await extract_message_content(view, paths)
        assert content.startswith("[表情: ") and content.endswith(".gif]"), content
        assert records and Path(records[0]["path"]).exists(), records
        assert Path(records[0]["path"]).read_bytes() == TINY_GIF, "saved sticker bytes mismatch"
        assert component_type(view) == "image", component_type(view)

        # 2. Normal reply: on_llm_response must NOT duplicate event.send
        ev1 = FakePipelineEvent("test:GroupMessage:100")
        assert cap_filter.filter(ev1, {}) is False
        resp = SimpleNamespace(completion_text="[quote]你好呀[/quote]", role="assistant", is_chunk=False, tools_call_name=None)
        await plugin.handle_capture_response(ev1, resp)
        assert plugin._capture_queue.empty(), "on_llm_response captured despite event.send hook"
        await ev1.send(MessageChain(chain=[Plain("你好呀")]))
        await drain(plugin, store)
        rows = await assistant_rows(store)
        assert len(rows) == 1 and rows[0]["content"] == "你好呀", rows

        # 3. send_meme tool during LLM loop + final reply -> 2 rows (sticker + text), no duplicate
        ev2 = FakePipelineEvent("test:GroupMessage:100")
        cap_filter.filter(ev2, {})
        sticker_msg = MessageChain(chain=[_OneBotSticker(file="base64://" + base64.b64encode(TINY_GIF).decode())])
        await ev2.send(sticker_msg)
        await drain(plugin, store)
        tool_resp = SimpleNamespace(completion_text="", role="tool", is_chunk=False, tools_call_name=["send_meme"], tools_call_args=[{"target": "开心"}])
        await plugin.handle_capture_response(ev2, tool_resp)
        final_resp = SimpleNamespace(completion_text="给你看个好玩的", role="assistant", is_chunk=False, tools_call_name=None)
        await plugin.handle_capture_response(ev2, final_resp)
        await ev2.send(MessageChain(chain=[Plain("给你看个好玩的")]))
        await drain(plugin, store)
        rows = await assistant_rows(store)
        assert len(rows) == 3, rows
        assert rows[1]["content_type"] == "image" and rows[1]["content"].startswith("[表情: "), rows[1]
        assert rows[2]["content"] == "给你看个好玩的", rows[2]
        assert rows[1]["turn_id"] == rows[2]["turn_id"] and rows[1]["turn_id"], "segments of same turn should share turn_id"

        # 4. Face emoji component
        ev3 = FakePipelineEvent("test:GroupMessage:100")
        cap_filter.filter(ev3, {})
        await ev3.send(MessageChain(chain=[Face(id=277)]))
        await drain(plugin, store)
        rows = await assistant_rows(store)
        assert len(rows) == 4 and rows[3]["content"] == "[表情:277]", rows[-1]

        # 5. Internal agent status chains must not be archived
        ev4 = FakePipelineEvent("test:GroupMessage:100")
        cap_filter.filter(ev4, {})
        await ev4.send(MessageChain(chain=[Plain("工具调用状态")], type="tool_call"))
        await ev4.send(MessageChain(chain=[Plain("统计信息")], type="agent_stats"))
        await ev4.send(MessageChain(chain=[Json(data={"a": 1})]))
        await drain(plugin, store)
        assert len(await assistant_rows(store)) == 4, await assistant_rows(store)

        # 6. Failed event.send is not archived
        ev5 = FakePipelineEvent("test:GroupMessage:100")
        cap_filter.filter(ev5, {})
        ev5.fail_send = True
        try:
            await ev5.send(MessageChain(chain=[Plain("发送失败的回复")]))
            raise AssertionError("expected send failure")
        except RuntimeError:
            pass
        await drain(plugin, store)
        assert len(await assistant_rows(store)) == 4

        # 7. agent_wakeup events are NOT hooked here (handled by send_by_session)
        wake = FakePipelineEvent("test:FriendMessage:2394211873")
        wake.event_kind = "agent_wakeup"
        from core.proactive import install_pipeline_send_hook

        assert install_pipeline_send_hook(plugin, wake) is False
        assert wake.get_extra("_archive_pipeline_send_hook_installed", False) is False

        # 8. Legacy llm mode: text from on_llm_response, sticker from event.send, no double text
        plugin.config["capture"]["assistant_source"] = "llm"
        ev6 = FakePipelineEvent("test:GroupMessage:100")
        cap_filter.filter(ev6, {})
        resp6 = SimpleNamespace(completion_text="旧口径文本", role="assistant", is_chunk=False, tools_call_name=None)
        await plugin.handle_capture_response(ev6, resp6)
        await ev6.send(MessageChain(chain=[Plain("旧口径文本")]))
        await ev6.send(MessageChain(chain=[_OneBotSticker(file="base64://" + base64.b64encode(TINY_GIF).decode())]))
        await drain(plugin, store)
        rows = await assistant_rows(store)
        assert len(rows) == 6, rows
        assert sum(1 for r in rows if r["content"] == "旧口径文本") == 1
        assert rows[-1]["content"].startswith("[表情: ") or rows[-2]["content"].startswith("[表情: ")

        print("STICKER_OK")
    finally:
        main_module.set_active_plugin(None)
        plugin._terminating = True
        for t in list(plugin._tasks):
            t.cancel()
        await store.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
