"""Offline tests for forward-reader integration in extract_message_content."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot.core.message.components import Forward, Plain  # noqa: E402
from core.text import extract_message_content  # noqa: E402


class _FakeForwardEvent:
    message_str = ""

    def __init__(self, comps):
        self._comps = comps

    def get_messages(self):
        return list(self._comps)


async def _run() -> None:
    comps = [Forward(id="fwd_123"), Plain("转个乐子")]

    # 1) Without context -> fallback exact legacy format (backward compatible)
    out0 = await extract_message_content(_FakeForwardEvent(comps))
    assert "[转发: fwd_123]" in out0, out0

    # 2) With context but no service -> graceful fallback
    ctx_none = SimpleNamespace(service=None)
    out1 = await extract_message_content(_FakeForwardEvent(comps), None, ctx_none)
    assert "[转发: fwd_123]" in out1, out1

    # 3) Service raises -> graceful fallback, no exception escapes
    class _RaisingService:
        async def require(self, pid, sid, timeout=0):
            raise RuntimeError("service unavailable")

    out2 = await extract_message_content(_FakeForwardEvent(comps), None, SimpleNamespace(service=_RaisingService()))
    assert "[转发: fwd_123]" in out2, out2

    # 4) Service available -> real forward summary written into archive text
    called = []

    class _Handle:
        async def summarize_event(self, ev, max_chars=200):
            called.append((max_chars, ev))
            return "[合并转发·共2条] 阿明：看这张图 / 阿杰：[图片] 笑死"

    class _ServiceReg:
        async def require(self, pid, sid, timeout=0):
            assert pid in ("acceleratoryue/astrbot_plugin_better_qq_chat", "acceleratoryue/astrbot_plugin_forward_reader")
            assert sid == "forward-reader"
            assert timeout == 0
            return _Handle()

    ev3 = _FakeForwardEvent([Forward(id="fwd_999"), Plain("看这个")])
    out3 = await extract_message_content(ev3, None, SimpleNamespace(service=_ServiceReg()))
    assert "[合并转发·共2条]" in out3 and "笑死" in out3, out3
    assert "看这个" in out3, out3
    assert len(called) == 1, f"expected summarize_event called once per event, got {len(called)}"

    # 5) Event already contains full text injected by forward_reader (message_str) -> skip duplicate summary
    ev4 = _FakeForwardEvent([Forward(id="fwd_999")])
    ev4.message_str = "【合并转发内容开始】...【合并转发内容结束】"
    out4 = await extract_message_content(ev4, None, SimpleNamespace(service=_ServiceReg()))
    assert "[转发: fwd_999]" in out4, out4

    # 6) Non-forward events never touch context.service
    out5 = await extract_message_content(_FakeForwardEvent([Plain("普通文字")]), None, SimpleNamespace(service=_ServiceReg()))
    assert out5 == "普通文字", out5


asyncio.run(_run())
print("FORWARD_SUMMARY_OK")
