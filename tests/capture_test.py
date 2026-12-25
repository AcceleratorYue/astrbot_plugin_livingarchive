"""Capture-path smoke test without a running AstrBot instance."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ROOT))

from astrbot.api.platform import MessageType  # noqa: E402
from astrbot.core.message.components import Plain  # noqa: E402

import astrbot_plugin_livingarchive.main as main_module  # noqa: E402
from core.access import LMPolicy  # noqa: E402


class FakePolicy:
    def __init__(self, blacklist: tuple[str, ...] = ()) -> None:
        self.blacklist = blacklist
        self.mode = "session"
        self.ignore_platform = False

    def get(self) -> LMPolicy:
        return LMPolicy(mode=self.mode, blacklist=self.blacklist)

    def is_blacklisted(self, session_id: str, group_id: str = "") -> bool:
        return any(session_id.endswith(":" + x) or session_id == x for x in self.blacklist)

    def identity(self, platform: str, sender_id: str, sender_name: str = "") -> str:
        return sender_id or sender_name


class FakeEvent:
    def __init__(self, session: str, sender: str, text: str, group: str = "100") -> None:
        self.unified_msg_origin = session
        self._sender = sender
        self._group = group
        self._extras: dict[str, object] = {}
        self.message_obj = SimpleNamespace(
            message_id=f"msg-{time.time_ns()}-{id(self)}",
            timestamp=time.time(),
            raw_message={"text": text},
            sender=SimpleNamespace(user_id=sender, nickname=sender),
            self_id="bot",
        )
        self._text = text
        self._type = MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE

    def get_messages(self):
        return [Plain(self._text)]

    def get_message_type(self):
        return self._type

    def get_group_id(self):
        return self._group

    def get_platform_name(self):
        return "test"

    def get_sender_id(self):
        return self._sender

    def get_sender_name(self):
        return self._sender

    def get_self_id(self):
        return "bot"

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value


def make_plugin(policy: FakePolicy):
    plugin = main_module.LivingArchivePlugin.__new__(main_module.LivingArchivePlugin)
    plugin.config = {
        "capture": {
            "enabled": True,
            "redact_patterns": ["secret\\d+"],
            "include_tool_messages": True,
        }
    }
    plugin._initialized = True
    plugin._terminating = False
    plugin._capture_queue = asyncio.Queue()
    plugin._tasks = set()
    plugin.policy = policy
    from core.proactive import ProactiveSendCapture

    plugin._proactive_capture = ProactiveSendCapture(plugin)

    def track(coro):
        task = asyncio.create_task(coro)
        plugin._tasks.add(task)
        return task

    plugin._track = track
    return plugin


async def main() -> None:
    policy = FakePolicy()
    plugin = make_plugin(policy)
    main_module.set_active_plugin(plugin)
    capture_filter = main_module.ArchiveCaptureFilter(False)
    event = FakeEvent("test:GroupMessage:100", "u1", "你好 生日 快乐 secret123")
    assert capture_filter.filter(event, {}) is False
    for _ in range(50):
        if not plugin._capture_queue.empty():
            break
        await asyncio.sleep(0.01)
    row = await asyncio.wait_for(plugin._capture_queue.get(), timeout=1)
    assert row["role"] == "user"
    assert row["content"] == "你好 生日 快乐 [REDACTED]"
    assert row["session_id"] == "test:GroupMessage:100"
    assert row["sender_identity"] == "u1"

    # Blacklisted session must not be queued.
    policy.blacklist = ("test:GroupMessage:200",)
    event2 = FakeEvent("test:GroupMessage:200", "u2", "黑名单消息")
    capture_filter.filter(event2, {})
    await asyncio.sleep(0.05)
    assert plugin._capture_queue.empty(), "blacklisted event was captured"

    # Assistant row.
    event3 = FakeEvent("test:GroupMessage:100", "u1", "原始提问")
    plugin._schedule_capture(event3, role="user")
    await asyncio.sleep(0.05)
    await plugin._capture_queue.get()
    resp = SimpleNamespace(completion_text="这是回答", role="assistant", is_chunk=False, tools_call_name=None)
    plugin._schedule_capture(event3, role="assistant", resp=resp)
    for _ in range(50):
        if not plugin._capture_queue.empty():
            break
        await asyncio.sleep(0.01)
    arow = await asyncio.wait_for(plugin._capture_queue.get(), timeout=1)
    assert arow["role"] == "assistant" and arow["content"] == "这是回答"

    # Tool-call rows are opt-in and capture the call name + arguments.
    tool_resp = SimpleNamespace(
        completion_text="",
        role="assistant",
        is_chunk=False,
        tools_call_name=["search_chat_archive"],
        tools_call_args=[{"query": "生日"}],
    )
    plugin._schedule_capture(event3, role="tool", resp=tool_resp)
    for _ in range(50):
        if not plugin._capture_queue.empty():
            break
        await asyncio.sleep(0.01)
    trow = await asyncio.wait_for(plugin._capture_queue.get(), timeout=1)
    assert trow["role"] == "tool" and "search_chat_archive" in trow["content"]
    main_module.set_active_plugin(None)
    print("CAPTURE_OK")


if __name__ == "__main__":
    asyncio.run(main())
