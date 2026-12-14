"""Capture 去重 + 媒体跨天复用 + 保留期刷新。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ROOT))

from astrbot.core.message.components import Image, Plain  # noqa: E402

import astrbot_plugin_livingarchive.main as main_module  # noqa: E402
from capture_test import FakeEvent, FakePolicy, make_plugin  # noqa: E402
from core.media import MediaService  # noqa: E402


class FakeMediaPlugin:
    def __init__(self, root: Path):
        self.data_dir = root / "data"
        self.config = {
            "capture": {
                "save_media": True,
                "media_dir": "media",
                "media_keep_days": 30,
                "media_max_file_mb": 50,
            }
        }


class FakeMsgEvent:
    def __init__(self, messages):
        self._messages = messages

    def get_messages(self):
        return self._messages


async def test_capture_dedupe() -> None:
    plugin = make_plugin(FakePolicy())
    main_module.set_active_plugin(plugin)
    capture_filter = main_module.ArchiveCaptureFilter(False)
    try:
        event = FakeEvent("test:GroupMessage:100", "u1", "同一条消息")
        capture_filter.filter(event, {})
        # 模拟 on_llm_request 对同一事件再次调度
        plugin._schedule_capture(event, role="user")
        if plugin._tasks:
            await asyncio.gather(*list(plugin._tasks))
        assert plugin._capture_queue.qsize() == 1, f"duplicate capture: {plugin._capture_queue.qsize()}"

        # 同 message_id 的新事件对象（如上游重建事件）在 TTL 内也不再捕获
        dup = FakeEvent("test:GroupMessage:100", "u1", "同一条消息")
        dup.message_obj.message_id = event.message_obj.message_id
        capture_filter.filter(dup, {})
        if plugin._tasks:
            await asyncio.gather(*list(plugin._tasks))
        assert plugin._capture_queue.qsize() == 1, "same message_id captured twice"

        # 不同 message_id 正常捕获
        other = FakeEvent("test:GroupMessage:100", "u1", "另一条消息")
        capture_filter.filter(other, {})
        if plugin._tasks:
            await asyncio.gather(*list(plugin._tasks))
        assert plugin._capture_queue.qsize() == 2
    finally:
        main_module.set_active_plugin(None)


async def test_media_cross_day_reuse_and_retention_refresh() -> None:
    root = Path(tempfile.mkdtemp(prefix="livingarchive_dedupe_"))
    payload = b"same-image-bytes" * 100
    source = root / "source.jpg"
    source.write_bytes(payload)
    sha24 = hashlib.sha256(payload).hexdigest()[:24]
    old_day = root / "data" / "media" / "2026" / "01" / "01"
    old_day.mkdir(parents=True)
    old_file = old_day / f"{sha24}.jpg"
    old_file.write_bytes(payload)
    old_ts = time.time() - 20 * 86400
    os.utime(old_file, (old_ts, old_ts))

    service = MediaService(FakeMediaPlugin(root))
    event = FakeMsgEvent([Plain("看图"), Image.fromFileSystem(str(source))])
    records, paths = await service.save_event_media(event)
    assert len(records) == 1
    # 复用旧日期目录里的同一内容文件，不新建今日副本
    assert Path(records[0]["path"]) == old_file.resolve(), records[0]["path"]
    media_files = [p for p in (root / "data" / "media").rglob("*") if p.is_file()]
    assert len(media_files) == 1, media_files
    # 复用会刷新 mtime → 按 30 天保留期不会被清掉
    assert old_file.stat().st_mtime > old_ts + 86400
    result = await service.prune()
    assert result["removed"] == 0, result
    assert old_file.is_file()
    print("DEDUPE_OK")


async def main() -> None:
    await test_capture_dedupe()
    await test_media_cross_day_reuse_and_retention_refresh()
    print("DEDUPE_OK")


if __name__ == "__main__":
    asyncio.run(main())
