"""LivingArchive: persistent raw chat archive for AstrBot.

Captures all messages (except LivingMemory-blacklisted sessions), indexes them
with BM25 + window embeddings, and exposes raw-record search tools. It is an
evidence layer next to LivingMemory, not a second summarizer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
import weakref
import zlib
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.event.filter import CustomFilter, PermissionType, permission_type
from astrbot.api.platform import MessageSession, MessageType
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools

try:
    from .service_compat import provide_services
    from .service_protocol import ArchiveReadService
except ImportError:  # pragma: no cover
    from service_compat import provide_services  # type: ignore[no-redef]
    from service_protocol import ArchiveReadService  # type: ignore[no-redef]


def _make_probe_event(session_id: str) -> Any:
    umo = str(session_id or "").strip()
    parts = umo.split(":", 2)
    plat = parts[0] if parts else ""
    mtype = parts[1] if len(parts) > 1 else ""
    gid = parts[2].strip() if (len(parts) > 2 and "Group" in mtype) else ""
    return type(
        "_ArchiveServiceEvent",
        (),
        {
            "unified_msg_origin": umo,
            "get_platform_name": staticmethod(lambda: plat),
            "get_group_id": staticmethod(lambda: gid),
            "get_sender_id": staticmethod(lambda: ""),
            "get_sender_name": staticmethod(lambda: ""),
        },
    )()


class _ArchiveReadServiceImpl:
    def __init__(self, plugin: "LivingArchivePlugin") -> None:
        self._plugin = plugin

    async def search(
        self, query: str, *, session_id: str = "", limit: int = 8
    ) -> dict[str, Any]:
        if not self._plugin._initialized or self._plugin._terminating:
            return {"ok": False, "error": "LivingArchive is not ready", "results": []}
        ev = _make_probe_event(session_id)
        resp = await self._plugin.search.search(
            ev, str(query or ""), limit=max(1, min(20, int(limit or 8)))
        )
        return self._plugin._bounded_payload(resp)

    async def recent(
        self, session_id: str, *, limit: int = 20, after: str = "", before: str = ""
    ) -> dict[str, Any]:
        if not self._plugin._initialized or self._plugin._terminating:
            return {"ok": False, "error": "LivingArchive is not ready", "messages": []}
        ev = _make_probe_event(session_id)
        return await self._plugin.search.range_messages(
            ev,
            session_id=str(session_id or ""),
            after=str(after or ""),
            before=str(before or ""),
            limit=max(1, min(100, int(limit or 20))),
        )

    async def stats(
        self, session_id: str = "", *, after: str = "", before: str = ""
    ) -> dict[str, Any]:
        if not self._plugin._initialized or self._plugin._terminating:
            return {"ok": False, "error": "LivingArchive is not ready"}
        if session_id:
            ev = _make_probe_event(session_id)
            return await self._plugin.search.range_stats(
                ev, session_id=str(session_id), after=str(after or ""), before=str(before or "")
            )
        meta = await self._plugin.store.session_meta()
        return {"ok": True, **meta}

from .core.access import PolicyManager, is_blacklisted
from .core.config import as_bool, cfg
from .core.embedding import EmbeddingService
from .core.importer import import_journal
from .core.lm_bridge import LivingMemoryBridge
from .core.maintenance import MaintenanceService
from .core.media import MediaService
from .core.page_api import ArchivePageApi
from .core.persona import resolve_persona_id
from .core.proactive import (
    ChainMessageView,
    ProactiveSendCapture,
    install_pipeline_send_hook,
    resolve_bot_self_id,
)
from .core.search import ArchiveSearch
from .core.sender import row_sender_label
from .core.store import ArchiveStore
from .core.text import (
    component_type,
    dedup_hash,
    dump_json,
    extract_message_content,
    format_ts,
    is_image_component,
    reply_target,
    safe_timestamp,
    sha1_text,
    truncate,
)
from .core.tools import (
    ArchiveRangeTool,
    ArchiveReadTool,
    ArchiveSearchTool,
    ArchiveStatsTool,
    ArchiveVerifyTool,
)

_ACTIVE_PLUGIN_REF: weakref.ReferenceType | None = None


def set_active_plugin(plugin: Any) -> None:
    global _ACTIVE_PLUGIN_REF
    _ACTIVE_PLUGIN_REF = weakref.ref(plugin) if plugin is not None else None


def get_active_plugin() -> Any:
    if _ACTIVE_PLUGIN_REF is None:
        return None
    return _ACTIVE_PLUGIN_REF()


class ArchiveCaptureFilter(CustomFilter):
    """Schedule capture for every event without waking AstrBot's pipeline."""

    def __init__(self, raise_error: bool = True, plugin: Any = None, **kwargs: Any) -> None:
        if not isinstance(raise_error, bool) and plugin is None:
            plugin = raise_error
            raise_error = True
        super().__init__(raise_error=raise_error, **kwargs)

    def filter(self, event: AstrMessageEvent, cfg_data: Any) -> bool:
        plugin = get_active_plugin()
        if plugin is None or getattr(plugin, "_terminating", False):
            return False
        try:
            plugin._schedule_capture(event, role="user")
        except Exception as exc:
            logger.debug(f"[LivingArchive] passive capture scheduling failed: {exc}")
        return False


class LivingArchivePlugin(Star):
    def __init__(self, context: Context, config: dict[str, Any]):
        super().__init__(context)
        self.context = context
        self.config = config or {}
        self.data_dir = Path(str(StarTools.get_data_dir("astrbot_plugin_livingarchive")))
        configured_db = str(cfg(self.config, "storage.db_path", "") or "").strip()
        db_path = Path(configured_db) if configured_db else self.data_dir / "archive.db"
        if not db_path.is_absolute():
            db_path = self.data_dir / db_path
        self.db_path = db_path
        self.policy = PolicyManager(
            str(self.data_dir),
            follow_scope=as_bool(cfg(self.config, "access.follow_livingmemory_scope", True), True),
        )
        self.store = ArchiveStore(self.db_path)
        self.media = MediaService(self)
        self.embedding = EmbeddingService(self)
        self.search = ArchiveSearch(self)
        self.maintenance = MaintenanceService(self)
        self.page_api = ArchivePageApi(self)
        self.lm_bridge = LivingMemoryBridge(
            str(self.data_dir),
            str(cfg(self.config, "livingmemory.data_dir", "") or ""),
        )
        self.page_api.register_routes()
        self._capture_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._tasks: set[asyncio.Task] = set()
        # 最近已调度的用户消息捕获键（umo|message_id）：filter 与 on_llm_request 去重
        self._recent_capture_keys: dict[str, float] = {}
        self._writer_task: asyncio.Task | None = None
        self._partial_task: asyncio.Task | None = None
        self._initialized = False
        self._terminating = False
        self._llm_tools_registered = False
        self._last_partial_flush = 0.0
        self._tool_cache: dict[str, tuple[float, str, int, bool]] = {}
        self._proactive_capture = ProactiveSendCapture(self)
        set_active_plugin(self)
        self._init_started = False
        self._providers_bootstrapped = False

    async def initialize(self) -> None:
        """发布 archive-read 官方服务并启动后台存储/索引初始化。"""
        provide_services(self.context, (ArchiveReadService, _ArchiveReadServiceImpl(self)))
        if not self._init_started:
            self._init_started = True
            self._track(self._initialize())

    # ------------------------------------------------------------------ lifecycle
    def _track(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(f"[LivingArchive] background task failed: {exc}", exc_info=exc)

    async def _initialize(self) -> None:
        try:
            await self.store.open()
            await self.embedding.resolve()
            self.embedding.start()
            await self.maintenance.start()
            self._writer_task = self._track(self._writer_loop())
            self._partial_task = self._track(self._partial_loop())
            self._install_outbound_hooks()
            if as_bool(cfg(self.config, "tools.enabled", True), True):
                self._register_tools()
            self._initialized = True
            meta = await self.store.session_meta()
            logger.info(
                f"[LivingArchive] 初始化完成: 消息 {meta['messages']} 条, "
                f"会话 {meta['sessions']} 个, 窗口 {meta['windows']} 个, DB {self.db_path}"
            )
            official_enabled, official_max = self._official_history_settings()
            if official_enabled:
                logger.warning(
                    "[LivingArchive] AstrBot 内置 get_group_message_history 已开启"
                    f"（上限 {official_max} 条）；与 Archive 的 range/stats 工具功能重叠，"
                    "建议在 AstrBot 配置中关闭 group_message_history_enable，或仅让模型用 Archive 做统计/时段查询。"
                )
        except Exception as exc:
            logger.error(f"[LivingArchive] 初始化失败: {exc}", exc_info=True)

    def _official_history_settings(self) -> tuple[bool, int]:
        try:
            config_path = Path(self.data_dir).resolve().parent.parent / "cmd_config.json"
            with open(config_path, "r", encoding="utf-8-sig") as fh:
                config = json.load(fh)
            settings = config.get("provider_ltm_settings", {}) or {}
            return bool(settings.get("group_message_history_enable", False)), int(
                settings.get("group_message_history_max_cnt", 700)
            )
        except Exception:
            return False, 700

    def _register_tools(self) -> None:
        if self._llm_tools_registered:
            return
        try:
            self.context.add_llm_tools(
                ArchiveSearchTool(plugin=self),
                ArchiveReadTool(plugin=self),
                ArchiveVerifyTool(plugin=self),
                ArchiveRangeTool(plugin=self),
                ArchiveStatsTool(plugin=self),
            )
            self._llm_tools_registered = True
            logger.info(
                "[LivingArchive] 已注册 search/read/verify/range/stats 工具"
            )
        except Exception as exc:
            logger.warning(f"[LivingArchive] 注册 LLM 工具失败: {exc}")

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self) -> None:
        self._providers_bootstrapped = True
        if not self._terminating:
            self._install_outbound_hooks()
            await self.embedding.resolve(force=True)
            self.embedding.kick()

    async def terminate(self) -> None:
        self._terminating = True
        self._proactive_capture.uninstall()
        set_active_plugin(None)
        try:
            await asyncio.wait_for(self._capture_queue.join(), timeout=5)
        except asyncio.TimeoutError:
            logger.warning("[LivingArchive] 关闭时仍有未写入消息，等待超时")
        for task in (self._writer_task, self._partial_task):
            if task is not None:
                task.cancel()
        await self.maintenance.stop()
        await self.embedding.stop()
        try:
            await self.store.close()
        except Exception:
            pass
        logger.info("[LivingArchive] 已关闭")

    # ------------------------------------------------------------------ capture
    @property
    def enabled(self) -> bool:
        return as_bool(cfg(self.config, "capture.enabled", True), True)

    def _assistant_source_mode(self) -> str:
        value = str(cfg(self.config, "capture.assistant_source", "sent") or "sent").strip().lower()
        return "llm" if value == "llm" else "sent"

    def _outbound_capture_enabled(self) -> bool:
        return (
            self.enabled
            and not self._terminating
            and self._initialized
            and as_bool(cfg(self.config, "capture.include_proactive_sends", True), True)
        )

    def _install_outbound_hooks(self) -> None:
        if not self.enabled or self._terminating:
            return
        try:
            count = self._proactive_capture.ensure_installed(force=True)
            logger.info(
                f"[LivingArchive] 主动消息（send_message_to_user / cron / context.send_message）"
                f"捕获钩子已挂载，覆盖平台适配器 {count} 个"
            )
        except Exception as exc:
            logger.warning(f"[LivingArchive] 主动消息捕获钩子挂载失败: {exc}")

    def _schedule_outbound_capture(
        self,
        *,
        platform_obj: Any,
        session: Any,
        components: list[Any],
        plain_text: str,
        reply_to: str,
    ) -> None:
        """在平台主动通道发送成功后，把实际发出的内容记入捕获队列。"""
        if not self._outbound_capture_enabled():
            return
        try:
            target = (
                MessageSession.from_str(session)
                if isinstance(session, str)
                else session
            )
            session_id = str(target)
            platform_id = str(getattr(target, "platform_id", "") or "")
            raw_session_id = str(getattr(target, "session_id", "") or "")
            message_type = getattr(target, "message_type", None)
            is_group = message_type == MessageType.GROUP_MESSAGE or (
                isinstance(message_type, str) and message_type == "GroupMessage"
            )
        except Exception:
            return
        if not session_id or ":" not in session_id:
            return
        group_id = raw_session_id.split("_")[-1] if (is_group and raw_session_id) else ""
        if self.policy.is_blacklisted(session_id, group_id):
            return
        try:
            platform_name = str(platform_obj.meta().name or "").strip()
        except Exception:
            platform_name = platform_id
        self._track(
            self._enqueue_outbound_row(
                platform_name=platform_name or platform_id,
                session_id=session_id,
                is_group=is_group,
                group_id=group_id,
                components=list(components),
                plain_text=str(plain_text or ""),
                reply_to=str(reply_to or ""),
                platform_obj=platform_obj,
            )
        )

    async def _enqueue_outbound_row(
        self,
        *,
        platform_name: str,
        session_id: str,
        is_group: bool,
        group_id: str,
        components: list[Any],
        plain_text: str,
        reply_to: str,
        platform_obj: Any,
    ) -> None:
        if self._terminating:
            return
        try:
            view = ChainMessageView(components, plain_text)
            media_records: list[dict[str, Any]] = []
            media_paths: dict[int, str] = {}
            media_service = getattr(self, "media", None)
            if media_service is not None:
                try:
                    media_records, media_paths = await media_service.save_event_media(view)
                except Exception as exc:
                    logger.debug(f"[LivingArchive] outbound media capture failed: {exc}")
            content = self._redact(await extract_message_content(view, media_paths, getattr(self, 'context', None))).strip()
            if not content:
                content = self._redact(plain_text).strip()
            if not content:
                return
            now = time.time()
            probe = _make_probe_event(session_id)
            try:
                persona_id = str(await resolve_persona_id(self.context, probe) or "")
            except Exception:
                persona_id = ""
            sender_id = resolve_bot_self_id(platform_obj, session_id)
            sender_name = "Bot"
            sender_identity = f"bot:{sender_id}" if sender_id else "bot"
            turn_id = uuid.uuid4().hex
            digest = sha1_text(
                f"{platform_name}|{session_id}|assistant|proactive|{turn_id}|{content}"
            )
            row = {
                "platform": platform_name,
                "session_id": session_id,
                "session_type": "group" if is_group else "private",
                "group_id": group_id,
                "message_id": "",
                "turn_id": turn_id,
                "role": "assistant",
                "persona_id": persona_id,
                "origin": "live",
                "sender_id": sender_id,
                "sender_name": sender_name,
                "sender_identity": sender_identity,
                "content": content,
                "content_type": component_type(view),
                "reply_to": reply_to,
                "timestamp": now,
                "captured_at": now,
                "raw_json": None,
                "media_json": dump_json(media_records),
                "dedup_hash": digest,
            }
            await self._capture_queue.put(row)
        except Exception as exc:
            logger.debug(f"[LivingArchive] outbound capture failed: {exc}")

    def _schedule_capture(
        self,
        event: AstrMessageEvent,
        *,
        role: str,
        resp: LLMResponse | None = None,
    ) -> None:
        if not self.enabled or self._terminating or not self._initialized:
            return
        try:
            if role == "user" and str(event.get_sender_id() or "") == str(event.get_self_id() or ""):
                return
        except Exception:
            pass
        if self._skip_event(event):
            return
        # 在事件实例上包装 event.send，捕获普通回复 / send_meme / 表情补发等实际发出的链；
        # 需放在用户去重 return 之前，保证被 on_llm_request 去重的事件也已挂钩。
        try:
            install_pipeline_send_hook(self, event)
        except Exception:
            pass
        # 同一事件会被 ArchiveCaptureFilter（全量消息）与 on_llm_request（唤醒消息）
        # 各调度一次；这里按事件 extra + (umo, message_id) 去重，避免媒体重复下载/重复建行。
        if role == "user":
            try:
                self._proactive_capture.ensure_installed()
            except Exception:
                pass
            try:
                mid = str(getattr(event.message_obj, "message_id", "") or "")
                umo = str(event.unified_msg_origin or "")
                already = bool(event.get_extra("_archive_user_capture_scheduled"))
            except Exception:
                mid = umo = ""
                already = False
            if already:
                return
            if mid:
                now = time.time()
                ttl = 120.0
                key = f"{umo}|{mid}"
                recent = getattr(self, "_recent_capture_keys", None)
                if recent is None:
                    recent = {}
                    self._recent_capture_keys = recent
                seen = recent.get(key)
                if seen is not None and now - seen <= ttl:
                    try:
                        event.set_extra("_archive_user_capture_scheduled", True)
                    except Exception:
                        pass
                    return
                if len(recent) > 1024:
                    cutoff = now - ttl
                    for stale in [k for k, v in recent.items() if v < cutoff]:
                        recent.pop(stale, None)
                recent[key] = now
            try:
                event.set_extra("_archive_user_capture_scheduled", True)
            except Exception:
                pass
        self._track(self._capture_event(event, role=role, resp=resp))
    def _skip_event(self, event: AstrMessageEvent) -> bool:
        try:
            if getattr(event, "event_kind", "") == "agent_wakeup":
                return True
            if str(event.get_platform_name() or "").lower() == "cron":
                return True
        except Exception:
            pass
        try:
            session_id = str(event.unified_msg_origin or "")
            group_id = str(event.get_group_id() or "")
        except Exception:
            return True
        if not session_id:
            return True
        return self.policy.is_blacklisted(session_id, group_id)

    async def _capture_event(
        self,
        event: AstrMessageEvent,
        *,
        role: str,
        resp: LLMResponse | None = None,
    ) -> None:
        try:
            row = await self._build_row(event, role=role, resp=resp)
            if row is None:
                return
            await self._capture_queue.put(row)
        except Exception as exc:
            logger.debug(f"[LivingArchive] capture failed: {exc}")

    def _redact(self, text: str) -> str:
        patterns = cfg(self.config, "capture.redact_patterns", []) or []
        if not isinstance(patterns, list):
            return text
        result = str(text or "")
        for raw in patterns:
            pattern = str(raw or "").strip()
            if not pattern:
                continue
            try:
                result = re.sub(pattern, "[REDACTED]", result)
            except re.error:
                logger.warning(f"[LivingArchive] invalid redact pattern ignored: {pattern!r}")
        return result

    def _window_settings(self) -> tuple[int, int]:
        mode = str(cfg(self.config, "embedding.mode", "window") or "window").lower()
        if mode == "message":
            return 1, 0
        try:
            window_size = max(2, int(cfg(self.config, "capture.window_size", 8)))
        except (TypeError, ValueError):
            window_size = 8
        try:
            overlap = max(0, int(cfg(self.config, "capture.window_overlap", 2)))
        except (TypeError, ValueError):
            overlap = 2
        return window_size, overlap

    async def _build_row(
        self,
        event: AstrMessageEvent,
        *,
        role: str,
        resp: LLMResponse | None = None,
    ) -> dict[str, Any] | None:
        session_id = str(event.unified_msg_origin or "")
        if not session_id:
            return None
        platform = ""
        group_id = ""
        try:
            platform = str(event.get_platform_name() or "")
            group_id = str(event.get_group_id() or "")
        except Exception:
            pass
        is_group = False
        try:
            is_group = event.get_message_type() == MessageType.GROUP_MESSAGE
        except Exception:
            is_group = bool(group_id)
        turn_id = ""
        try:
            turn_id = str(event.get_extra("archive_turn_id", "") or "")
        except Exception:
            turn_id = ""
        persona_id = ""
        try:
            persona_id = str(await resolve_persona_id(self.context, event) or "")
        except Exception:
            persona_id = ""
        media_json = "[]"
        if role == "user":
            media_records: list[dict[str, Any]] = []
            media_paths: dict[int, str] = {}
            media_service = getattr(self, "media", None)
            if media_service is not None:
                try:
                    media_records, media_paths = await media_service.save_event_media(event)
                except Exception as exc:
                    logger.debug(f"[LivingArchive] media capture failed: {exc}")
            content = self._redact(await extract_message_content(event, media_paths, getattr(self, 'context', None)))
            if not content:
                return None
            if not turn_id:
                turn_id = uuid.uuid4().hex
                try:
                    event.set_extra("archive_turn_id", turn_id)
                except Exception:
                    pass
            sender_id = str(event.get_sender_id() or "")
            sender_name = str(event.get_sender_name() or "")
            sender_identity = self.policy.identity(platform, sender_id, sender_name)
            message_id = str(getattr(event.message_obj, "message_id", "") or "")
            timestamp = safe_timestamp(getattr(event.message_obj, "timestamp", None))
            content_type = component_type(event)
            reply_to = reply_target(event)
            media_json = dump_json(media_records)
            raw_json = None
            if as_bool(cfg(self.config, "capture.store_raw_json", False), False):
                try:
                    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
                    payload = self._redact(dump_json(raw)).encode("utf-8", "replace")
                    if len(payload) <= 50_000:
                        raw_json = zlib.compress(payload)
                except Exception:
                    raw_json = None
            digest = dedup_hash(platform, session_id, "user", message_id, timestamp, content, sender_id)
        elif role == "tool":
            names = [str(item) for item in (getattr(resp, "tools_call_name", None) or [])]
            args = getattr(resp, "tools_call_args", None) or []
            text = str(getattr(resp, "completion_text", "") or "").strip()
            payload = f"[tool: {', '.join(names) or 'unknown'}]"
            if args:
                payload += " " + dump_json(args)
            if text:
                payload += " " + text
            content = self._redact(payload)[:2000]
            if not content:
                return None
            if not turn_id:
                turn_id = uuid.uuid4().hex
            sender_id = str(event.get_self_id() or "")
            sender_name = "Bot"
            sender_identity = f"bot:{sender_id}" if sender_id else "bot"
            message_id = ""
            timestamp = time.time()
            content_type = "tool"
            reply_to = ""
            raw_json = None
            digest = sha1_text(f"{platform}|{session_id}|tool|{turn_id}|{content}")
        else:
            text = str(getattr(resp, "completion_text", "") or "").strip() if resp is not None else ""
            if not text:
                return None
            if not turn_id:
                turn_id = uuid.uuid4().hex
            content = self._redact(text)
            sender_id = str(event.get_self_id() or "")
            sender_name = "Bot"
            sender_identity = f"bot:{sender_id}" if sender_id else "bot"
            message_id = ""
            timestamp = time.time()
            content_type = "text"
            reply_to = ""
            raw_json = None
            digest = sha1_text(f"{platform}|{session_id}|assistant|{turn_id}|{content}")
        return {
            "platform": platform,
            "session_id": session_id,
            "session_type": "group" if is_group else "private",
            "group_id": group_id,
            "message_id": message_id,
            "turn_id": turn_id,
            "role": role,
            "persona_id": persona_id,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "sender_identity": sender_identity,
            "content": content,
            "content_type": content_type,
            "reply_to": reply_to,
            "timestamp": timestamp,
            "captured_at": time.time(),
            "raw_json": raw_json,
            "media_json": media_json,
            "dedup_hash": digest,
        }

    async def _writer_loop(self) -> None:
        while not self._terminating or not self._capture_queue.empty():
            first = await self._capture_queue.get()
            batch = [first]
            try:
                batch_size = max(1, int(cfg(self.config, "capture.batch_size", 50)))
            except (TypeError, ValueError):
                batch_size = 50
            try:
                flush_ms = max(50, int(cfg(self.config, "capture.flush_interval_ms", 500)))
            except (TypeError, ValueError):
                flush_ms = 500
            deadline = time.monotonic() + flush_ms / 1000.0
            while len(batch) < batch_size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    item = await asyncio.wait_for(self._capture_queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
                batch.append(item)
            try:
                await self._process_batch(batch)
            except Exception as exc:
                logger.error(f"[LivingArchive] batch write failed: {exc}", exc_info=True)
            finally:
                for _ in batch:
                    self._capture_queue.task_done()

    async def _process_batch(self, batch: list[dict[str, Any]]) -> None:
        inserted = await self.store.insert_messages(batch)
        if not inserted:
            return
        sessions = {row["session_id"] for row in batch}
        window_size, overlap = self._window_settings()
        try:
            max_chars = max(200, int(cfg(self.config, "embedding.max_chars", 2000)))
        except (TypeError, ValueError):
            max_chars = 2000
        try:
            created = await self.store.build_windows(
                sessions,
                window_size=window_size,
                overlap=overlap,
                max_chars=max_chars,
            )
            if created:
                self.embedding.kick()
                self.search.invalidate_vectors()
        except Exception as exc:
            logger.warning(f"[LivingArchive] window build failed: {exc}")

    async def _partial_loop(self) -> None:
        while not self._terminating:
            await asyncio.sleep(30)
            try:
                window_size, overlap = self._window_settings()
                created = await self.store.flush_partial_windows(
                    idle_seconds=int(cfg(self.config, "capture.window_idle_seconds", 120)),
                    window_size=window_size,
                    overlap=overlap,
                    max_chars=max(200, int(cfg(self.config, "embedding.max_chars", 2000))),
                )
                if created:
                    self.embedding.kick()
                    self.search.invalidate_vectors()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(f"[LivingArchive] partial window flush failed: {exc}")

    # ------------------------------------------------------------------ hooks
    @filter.custom_filter(ArchiveCaptureFilter, False)
    async def handle_passive_capture(self, event: AstrMessageEvent):
        """[Passive Filter Hook] Side-effect capture; filter always returns False."""
        return

    @filter.on_llm_request()
    async def handle_capture_request(self, event: AstrMessageEvent, req: ProviderRequest):
        self._schedule_capture(event, role="user")

    @filter.on_llm_response()
    async def handle_capture_response(self, event: AstrMessageEvent, resp: LLMResponse):
        if getattr(resp, "is_chunk", False) is True:
            return
        role = str(getattr(resp, "role", "") or "")
        tools = list(getattr(resp, "tools_call_name", None) or [])
        if role == "assistant" and not tools:
            # 默认以平台实际发出的消息链（event.send）为准：包含表情包/图片、已剥离标签的文本，
            # 且不会把被发送前门控拦截的回复误记进档案。仅在没有挂 event.send 钩子（或显式
            # 配置 assistant_source=llm）时退回旧的 on_llm_response 文本捕获。
            try:
                hooked = bool(event.get_extra("_archive_pipeline_send_hook_installed", False))
            except Exception:
                hooked = False
            if self._assistant_source_mode() != "llm" and hooked:
                return
            self._schedule_capture(event, role="assistant", resp=resp)
            return
        if as_bool(cfg(self.config, "capture.include_tool_messages", False), False):
            if tools or role == "tool":
                self._schedule_capture(event, role="tool", resp=resp)

    _PIPELINE_SKIP_TYPES = frozenset(
        {
            "tool_call",
            "tool_result",
            "agent_stats",
            "reasoning",
            "break",
            "audio_chunk",
            "chatui_error",
            "streaming_finish",
        }
    )

    def _schedule_pipeline_send_capture(self, event: Any, message: Any) -> None:
        """``event.send`` 成功后调度一条 Bot 实际发出消息的记录（含表情包/图片/Face）。"""
        if not self.enabled or self._terminating or not self._initialized:
            return
        if getattr(event, "event_kind", "") == "agent_wakeup":
            # wakeup 走 context_obj.send_message -> platform.send_by_session（已捕获）
            return
        if message is None:
            return
        mtype = str(getattr(message, "type", "") or "").strip().lower()
        if mtype in self._PIPELINE_SKIP_TYPES:
            return
        components = list(getattr(message, "chain", None) or [])
        if not components:
            return
        try:
            from astrbot.core.message.components import At, Reply

            if all(isinstance(c, (At, Reply)) for c in components):
                return
        except Exception:
            pass
        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        if not session_id:
            return
        try:
            group_id = str(event.get_group_id() or "")
        except Exception:
            group_id = ""
        if self.policy.is_blacklisted(session_id, group_id):
            return

        has_media = any(
            is_image_component(c)
            or c.__class__.__name__ in ("Face", "Record", "Video", "File")
            for c in components
        )
        # legacy 模式：文本仍由 on_llm_response 捕获，这里只补工具/装饰层发出的媒体与表情
        if self._assistant_source_mode() == "llm" and not has_media:
            return

        # 防同一 event 上多层包装在极短时间内对同一条链重复调度
        try:
            plain_join = "|".join(
                str(getattr(c, "text", "") or getattr(c, "file", "") or c.__class__.__name__)
                for c in components
            )
            sig = sha1_text(f"{mtype}|{plain_join}")
            now = time.time()
            if (
                event.get_extra("_archive_last_chain_sig") == sig
                and now - float(event.get_extra("_archive_last_chain_ts", 0.0) or 0.0) < 0.2
            ):
                return
            event.set_extra("_archive_last_chain_sig", sig)
            event.set_extra("_archive_last_chain_ts", now)
        except Exception:
            pass

        self._track(
            self._enqueue_pipeline_sent_row(
                event=event,
                components=components,
                session_id=session_id,
                group_id=group_id,
                plain_fallback="",
            )
        )

    async def _enqueue_pipeline_sent_row(
        self,
        *,
        event: Any,
        components: list[Any],
        session_id: str,
        group_id: str,
        plain_fallback: str,
    ) -> None:
        try:
            view = ChainMessageView(components, plain_fallback)
            media_records: list[dict[str, Any]] = []
            media_paths: dict[int, str] = {}
            media_service = getattr(self, "media", None)
            if media_service is not None:
                try:
                    media_records, media_paths = await media_service.save_event_media(view)
                except Exception as exc:
                    logger.debug(f"[LivingArchive] pipeline media capture failed: {exc}")
            content = self._redact(await extract_message_content(view, media_paths, getattr(self, 'context', None))).strip()
            if not content:
                content = self._redact(plain_fallback).strip()
            if not content:
                return
            now = time.time()
            try:
                platform = str(event.get_platform_name() or "")
            except Exception:
                platform = session_id.split(":", 1)[0]
            try:
                is_group = event.get_message_type() == MessageType.GROUP_MESSAGE
            except Exception:
                is_group = bool(group_id)
            try:
                persona_id = str(await resolve_persona_id(self.context, event) or "")
            except Exception:
                persona_id = ""
            turn_id = ""
            try:
                turn_id = str(event.get_extra("archive_turn_id", "") or "")
                if not turn_id:
                    turn_id = uuid.uuid4().hex
                    event.set_extra("archive_turn_id", turn_id)
            except Exception:
                turn_id = uuid.uuid4().hex
            sender_id = str(event.get_self_id() or "")
            sender_name = "Bot"
            sender_identity = f"bot:{sender_id}" if sender_id else "bot"
            reply_to = reply_target(view)
            ctype = component_type(view)
            if ctype == "unknown" and content.startswith("[表情:"):
                ctype = "face"
            row = {
                "platform": platform,
                "session_id": session_id,
                "session_type": "group" if is_group else "private",
                "group_id": group_id,
                "message_id": "",
                "turn_id": turn_id,
                "role": "assistant",
                "persona_id": persona_id,
                "origin": "live",
                "sender_id": sender_id,
                "sender_name": sender_name,
                "sender_identity": sender_identity,
                "content": content,
                "content_type": ctype,
                "reply_to": reply_to,
                "timestamp": now,
                "captured_at": now,
                "raw_json": None,
                "media_json": dump_json(media_records),
                "dedup_hash": sha1_text(
                    f"{platform}|{session_id}|assistant|{turn_id}|{uuid.uuid4().hex}|{content}"
                ),
            }
            await self._capture_queue.put(row)
        except Exception as exc:
            logger.debug(f"[LivingArchive] pipeline chain capture failed: {exc}")

    # ------------------------------------------------------------------ tools
    def _consume_tool_budget(self, event: AstrMessageEvent, kind: str = "search") -> bool:
        config_key = {
            "stats": "search.max_stats_calls_per_turn",
            "range": "search.max_range_calls_per_turn",
        }.get(kind, "search.max_tool_calls_per_turn")
        extra_key = {
            "stats": "archive_stats_calls",
            "range": "archive_range_calls",
        }.get(kind, "archive_tool_calls")
        default_limit = {"stats": 20, "range": 8}.get(kind, 3)
        try:
            max_calls = int(cfg(self.config, config_key, default_limit))
        except (TypeError, ValueError):
            max_calls = default_limit
        if max_calls <= 0:
            return True
        try:
            used = int(event.get_extra(extra_key, 0) or 0)
        except Exception:
            used = 0
        if used >= max_calls:
            return False
        try:
            event.set_extra(extra_key, used + 1)
        except Exception:
            pass
        return True

    def _bounded_payload(self, response: Any) -> dict[str, Any]:
        max_chars = max(300, int(cfg(self.config, "search.max_chars", 1500)))
        results: list[dict[str, Any]] = []
        for item in (response.results or [])[:10]:
            context = []
            for ctx in (item.get("context") or [])[:6]:
                context.append(
                    {
                        "message_id": ctx.get("message_id"),
                        "timestamp": ctx.get("timestamp"),
                        "sender": ctx.get("sender"),
                        "content": truncate(str(ctx.get("content") or ""), 300),
                    }
                )
            results.append(
                {
                    "message_id": item.get("message_id"),
                    "session_id": item.get("session_id"),
                    "timestamp": item.get("timestamp"),
                    "sender": item.get("sender"),
                    "content": truncate(str(item.get("content") or ""), 500),
                    "context": context,
                }
            )
        return {
            "ok": not bool(response.error),
            "scope": response.scope,
            "cross_session": response.cross_session,
            "count": response.count,
            "results": results,
            "text": truncate(response.text or "", max_chars),
        }

    async def tool_search(
        self,
        event: AstrMessageEvent,
        query: str,
        *,
        limit: int = 5,
        sender: str = "",
        after: str = "",
        before: str = "",
        context: int = 2,
    ) -> str:
        if not self._consume_tool_budget(event):
            return json.dumps(
                {"ok": False, "error": "tool call budget exceeded for this turn", "count": 0, "results": []},
                ensure_ascii=False,
            )
        started = time.perf_counter()
        policy = self.policy.get()
        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        viewer = ""
        try:
            viewer = policy.identity(
                str(event.get_platform_name() or ""),
                str(event.get_sender_id() or ""),
                str(event.get_sender_name() or ""),
            )
        except Exception:
            pass
        try:
            cache_seconds = max(0, int(cfg(self.config, "search.cache_seconds", 30)))
        except (TypeError, ValueError):
            cache_seconds = 30
        cache_key = sha1_text(
            json.dumps(
                [session_id, viewer, query, limit, sender, after, before, context, policy.mode],
                ensure_ascii=False,
            )
        )
        if cache_seconds > 0:
            cached = self._tool_cache.get(cache_key)
            if cached and time.time() - cached[0] < cache_seconds:
                await self.store.audit(
                    viewer_identity=viewer,
                    current_session=session_id,
                    scope_mode=policy.mode,
                    cross_session=cached[3],
                    query_hash=sha1_text(query),
                    query_text=query if as_bool(cfg(self.config, "access.log_query_text", False), False) else "",
                    result_count=cached[2],
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    error="",
                )
                return cached[1]
        error = ""
        response = None
        try:
            response = await self.search.search(
                event,
                query,
                limit=limit,
                sender=sender,
                after=after,
                before=before,
                context_messages=context,
            )
            error = response.error
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.warning(f"[LivingArchive] tool search failed: {exc}")
        latency_ms = (time.perf_counter() - started) * 1000.0
        try:
            await self.store.audit(
                viewer_identity=viewer,
                current_session=session_id,
                scope_mode=policy.mode,
                cross_session=bool(response.cross_session) if response else False,
                query_hash=sha1_text(query),
                query_text=query if as_bool(cfg(self.config, "access.log_query_text", False), False) else "",
                result_count=response.count if response else 0,
                latency_ms=latency_ms,
                error=error,
            )
        except Exception:
            pass
        if response is None:
            return json.dumps(
                {"ok": False, "error": error or "search failed", "count": 0, "results": []},
                ensure_ascii=False,
            )
        payload = self._bounded_payload(response)
        if response.error:
            payload["error"] = response.error
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
        if cache_seconds > 0 and not response.error and response.count > 0:
            if len(self._tool_cache) >= 128:
                try:
                    self._tool_cache.pop(next(iter(self._tool_cache)))
                except (StopIteration, KeyError):
                    pass
            self._tool_cache[cache_key] = (
                time.time(),
                encoded,
                response.count,
                response.cross_session,
            )
        return encoded

    async def tool_read(
        self,
        event: AstrMessageEvent,
        message_id: int,
        *,
        before: int = 2,
        after: int = 2,
    ) -> str:
        if not self._consume_tool_budget(event):
            return json.dumps(
                {"ok": False, "error": "tool call budget exceeded for this turn", "count": 0, "results": []},
                ensure_ascii=False,
            )
        started = time.perf_counter()
        policy = self.policy.get()
        session_id = str(getattr(event, "unified_msg_origin", "") or "")
        viewer = ""
        try:
            viewer = policy.identity(
                str(event.get_platform_name() or ""),
                str(event.get_sender_id() or ""),
                str(event.get_sender_name() or ""),
            )
        except Exception:
            pass
        response = None
        error = ""
        try:
            response = await self.search.read(event, int(message_id), before=before, after=after)
            error = response.error
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        latency_ms = (time.perf_counter() - started) * 1000.0
        try:
            await self.store.audit(
                viewer_identity=viewer,
                current_session=session_id,
                scope_mode=policy.mode,
                cross_session=bool(response.cross_session) if response else False,
                query_hash=f"read:{message_id}",
                query_text="" if not as_bool(cfg(self.config, "access.log_query_text", False), False) else f"read:{message_id}",
                result_count=response.count if response else 0,
                latency_ms=latency_ms,
                error=error,
            )
        except Exception:
            pass
        if response is None:
            return json.dumps({"ok": False, "error": error or "read failed"}, ensure_ascii=False)
        payload = self._bounded_payload(response)
        if response.error:
            payload["error"] = response.error
        return json.dumps(payload, ensure_ascii=False, default=str)

    async def tool_verify(self, event: AstrMessageEvent, memory_id: int) -> str:
        if not self._consume_tool_budget(event):
            return json.dumps(
                {"ok": False, "error": "tool call budget exceeded for this turn"},
                ensure_ascii=False,
            )
        admin_only = as_bool(cfg(self.config, "access.verify_tool_admin_only", True), True)
        if admin_only:
            try:
                is_admin = bool(event.is_admin())
            except Exception:
                is_admin = False
            if not is_admin:
                return json.dumps(
                    {"ok": False, "error": "verify_archive_memory is admin-only"},
                    ensure_ascii=False,
                )
        if not self.lm_bridge.available:
            return json.dumps(
                {"ok": False, "error": "LivingMemory database not found"},
                ensure_ascii=False,
            )
        try:
            result = await asyncio.to_thread(self.lm_bridge.verify, int(memory_id), self.db_path)
        except Exception as exc:
            return json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
            )
        if not result.get("ok"):
            return json.dumps(result, ensure_ascii=False, default=str)
        return json.dumps(
            {
                "ok": True,
                "memory_id": result["memory_id"],
                "created_at": result.get("created_at"),
                "session_id": result.get("session_id"),
                "summary": result.get("summary"),
                "key_facts": result.get("key_facts") or [],
                "fact_hits": result.get("fact_hits", 0),
                "fact_total": result.get("fact_total", 0),
                "source_count": result.get("source_count", 0),
                "archive_count": result.get("archive_count", 0),
                "source": (result.get("source") or [])[:12],
                "archive": (result.get("archive") or [])[:12],
            },
            ensure_ascii=False,
            default=str,
        )

    async def tool_range(
        self,
        event: AstrMessageEvent,
        *,
        session_id: str = "",
        after: str = "",
        before: str = "",
        sender: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        if not self._consume_tool_budget(event, "range"):
            return json.dumps(
                {"ok": False, "error": "range tool budget exceeded for this turn"},
                ensure_ascii=False,
            )
        try:
            result = await self.search.range_messages(
                event,
                session_id=session_id,
                after=after,
                before=before,
                sender=sender,
                limit=limit,
                offset=offset,
            )
        except Exception as exc:
            return json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False
            )
        if result.get("ok"):
            for item in result.get("messages", []):
                item["content"] = truncate(str(item.get("content") or ""), 2000)
        return json.dumps(result, ensure_ascii=False, default=str)

    async def tool_stats(
        self,
        event: AstrMessageEvent,
        *,
        session_id: str = "",
        after: str = "",
        before: str = "",
        sender: str = "",
        bucket: str = "",
    ) -> str:
        if not self._consume_tool_budget(event, "stats"):
            return json.dumps(
                {"ok": False, "error": "stats tool budget exceeded for this turn"},
                ensure_ascii=False,
            )
        try:
            result = await self.search.range_stats(
                event,
                session_id=session_id,
                after=after,
                before=before,
                sender=sender,
                bucket=bucket,
            )
        except Exception as exc:
            return json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False
            )
        return json.dumps(result, ensure_ascii=False, default=str)

    # ------------------------------------------------------------------ commands
    @filter.command_group("archive")
    def archive(self):
        """LivingArchive raw-record management"""
        pass

    @permission_type(PermissionType.ADMIN)
    @archive.command("stats")
    async def archive_stats(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        meta = await self.store.session_meta()
        policy = self.policy.get()
        session_counts = await self.store.session_message_counts()
        blocked_rows = sum(
            item["count"]
            for item in session_counts
            if policy.is_blacklisted(item["session_id"], item["group_id"])
        )
        size_mb = meta["db_bytes"] / 1024 / 1024
        maintenance = self.maintenance.stats()
        last_backup = maintenance.get("last_backup_at") or 0
        last_backup_text = (
            time.strftime("%Y-%m-%d %H:%M", time.localtime(float(last_backup)))
            if last_backup
            else "未备份"
        )
        yield event.plain_result(
            "LivingArchive 状态\n"
            f"模式: {policy.mode}（跟随 LivingMemory）\n"
            f"黑名单: {len(policy.blacklist)} 个会话 / 命中 {blocked_rows} 行\n"
            f"消息: {meta['messages']} 条 / 会话: {meta['sessions']} 个\n"
            f"窗口: {meta['windows']}（已 embedding {meta['windows_done']}，待处理 {meta['windows_pending']}）\n"
            f"DB: {size_mb:.1f} MB\n"
            f"保留: {maintenance.get('retention_days')} 天 / 备份保留: {maintenance.get('backup_keep_days')} 天\n"
            f"最近备份: {last_backup_text}\n"
            f"Embedding: {self.embedding.model or '未就绪'} (dim={self.embedding.dim or '?'})"
        )

    @permission_type(PermissionType.ADMIN)
    @archive.command("count")
    async def archive_count(
        self,
        event: AstrMessageEvent,
        after: str = "",
        before: str = "",
        sender: str = "",
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        result = await self.search.range_stats(
            event, after=after, before=before, sender=sender
        )
        if not result.get("ok"):
            yield event.plain_result(f"统计失败：{result.get('error')}")
            return
        lines = [
            f"当前会话消息数：{result.get('total')} 条"
            f"（归档总计 {result.get('archive_total')} 条）",
            f"时间范围：{result.get('first') or '不限'} ~ {result.get('last') or '不限'}",
            f"唯一发送者：{result.get('unique_senders')}；角色：{result.get('roles')}",
        ]
        sender_match = result.get("sender_match") or {}
        if sender and sender_match.get("ids"):
            refs = sender_match.get("refs") or []
            if sender_match.get("ambiguous"):
                lines.append(
                    f"发送者筛选「{sender}」匹配 {len(sender_match['ids'])} 个账号："
                    + "、".join(
                        str(ref.get("label") or ref.get("sender_id")) for ref in refs[:6]
                    )
                )
            else:
                refs0 = refs[0] if refs else {}
                names = [name for name in (refs0.get("names") or []) if name]
                extra = f"，历史昵称 {len(names)} 个" if len(names) > 1 else ""
                lines.append(
                    f"发送者筛选：{refs0.get('label') or sender}"
                    f"（{refs0.get('message_count', 0)} 条{extra}）"
                )
        top_senders = result.get("top_senders") or []
        if top_senders:
            lines.append(
                "Top 发送者："
                + "、".join(
                    f"{item.get('label') or item.get('sender')}({item.get('count')})"
                    for item in top_senders[:5]
                )
            )
        yield event.plain_result("\n".join(lines))

    @permission_type(PermissionType.ADMIN)
    @archive.command("check-blacklist")
    async def archive_check_blacklist(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        policy = self.policy.get()
        session_counts = await self.store.session_message_counts()
        lines = [f"黑名单检查（{len(policy.blacklist)} 项）"]
        total = 0
        for entry in policy.blacklist:
            matched = [
                item
                for item in session_counts
                if is_blacklisted((entry,), item["session_id"], item["group_id"])
            ]
            rows = sum(item["count"] for item in matched)
            total += rows
            suffix = " ✅ 0 行" if rows == 0 else " ⚠️ 有行，请检查"
            lines.append(f"- {entry}: {rows} 行{suffix}")
            for item in matched[:3]:
                lines.append(f"    {item['session_id']} ({item['count']} 行)")
        lines.append(f"合计命中: {total} 行")
        if total == 0:
            lines.append("结论：黑名单会话没有写入任何归档数据。")
        else:
            lines.append("结论：检测到黑名单数据；检索仍会排除，但需要确认是否历史数据。")
        yield event.plain_result("\n".join(lines))

    @permission_type(PermissionType.ADMIN)
    @archive.command("verify")
    async def archive_verify(
        self, event: AstrMessageEvent, memory_id: int
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        if not self.lm_bridge.available:
            yield event.plain_result("未找到 LivingMemory 数据库，无法核对")
            return
        try:
            result = await asyncio.to_thread(
                self.lm_bridge.verify, int(memory_id), self.db_path
            )
        except Exception as exc:
            yield event.plain_result(f"核对失败：{type(exc).__name__}: {exc}")
            return
        if not result.get("ok"):
            yield event.plain_result(f"未找到记忆 #{memory_id}")
            return
        lines = [
            f"记忆 #{result['memory_id']}（{result.get('created_at', '')}）",
            f"摘要: {str(result.get('summary') or '')[:500]}",
            f"关键事实: {'；'.join(result.get('key_facts') or [])[:500]}",
            f"源窗口: {result.get('source_count')} 条，归档匹配: {result.get('archive_count')} 条，"
            f"事实命中: {result.get('fact_hits')}/{result.get('fact_total')}",
        ]
        for item in (result.get("source") or [])[:6]:
            lines.append(
                f"[LM] {row_sender_label(item)}: {str(item.get('content') or '')[:180]}"
            )
        for item in (result.get("archive") or [])[:6]:
            lines.append(
                f"[Archive] {row_sender_label(item)}: {str(item.get('content') or '')[:180]}"
            )
        yield event.plain_result("\n".join(lines))

    @permission_type(PermissionType.ADMIN)
    @archive.command("search")
    async def archive_search(
        self, event: AstrMessageEvent, query: str, k: int = 5
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        response = await self.search.search(event, query, limit=k)
        yield event.plain_result(response.text or f"没有找到原文：{response.error}")

    @permission_type(PermissionType.ADMIN)
    @archive.command("get")
    async def archive_get(
        self, event: AstrMessageEvent, message_id: int, before: int = 2, after: int = 2
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        response = await self.search.read(event, message_id, before=before, after=after)
        yield event.plain_result(response.text or f"读取失败：{response.error}")

    @permission_type(PermissionType.ADMIN)
    @archive.command("rebuild-embeddings")
    async def archive_rebuild_embeddings(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        await self.store.reset_embeddings()
        self.embedding.kick()
        self.search.invalidate_vectors()
        yield event.plain_result("已重置窗口 embedding 状态，后台会重新生成。")

    @permission_type(PermissionType.ADMIN)
    @archive.command("rebuild-windows")
    async def archive_rebuild_windows(
        self, event: AstrMessageEvent, session_id: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        if session_id:
            sessions = [session_id]
        else:
            sessions = [
                item["session_id"]
                for item in await self.store.session_message_counts()
            ]
        try:
            window_size, overlap = self._window_settings()
            created = await self.store.rebuild_windows(
                sessions,
                window_size=window_size,
                overlap=overlap,
                max_chars=max(200, int(cfg(self.config, "embedding.max_chars", 2000))),
            )
            self.embedding.kick()
            self.search.invalidate_vectors()
            yield event.plain_result(
                f"已为 {len(sessions)} 个会话重建 {len(created)} 个窗口，后台会重新 embedding。"
            )
        except Exception as exc:
            yield event.plain_result(f"重建窗口失败：{type(exc).__name__}: {exc}")

    @permission_type(PermissionType.ADMIN)
    @archive.command("compact")
    async def archive_compact(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        try:
            result = await self.store.compact()
            before = int(result.get("before_bytes", 0)) / 1024 / 1024
            after = int(result.get("after_bytes", 0)) / 1024 / 1024
            yield event.plain_result(
                f"数据库压缩完成：{before:.2f} MB → {after:.2f} MB"
            )
        except Exception as exc:
            yield event.plain_result(f"压缩失败：{type(exc).__name__}: {exc}")

    @permission_type(PermissionType.ADMIN)
    @archive.command("backup")
    async def archive_backup(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        result = await self.maintenance.backup_now(trigger="manual")
        if result.get("ok"):
            size = int(result.get("size_bytes", 0)) / 1024 / 1024
            yield event.plain_result(
                f"备份完成：{result.get('path')}\n"
                f"大小 {size:.1f} MB，清理旧备份 {result.get('pruned', 0)} 个"
            )
        else:
            yield event.plain_result(f"备份失败：{result.get('error') or result.get('reason')}")

    @permission_type(PermissionType.ADMIN)
    @archive.command("prune")
    async def archive_prune(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        result = await self.maintenance.prune_now(trigger="manual")
        if result.get("ok"):
            yield event.plain_result(
                f"清理完成：删除 {result.get('deleted', 0)} 条超过 "
                f"{result.get('retention_days')} 天的原文；窗口已重建。"
            )
        else:
            yield event.plain_result(f"未清理：{result.get('reason') or result.get('error')}")

    @permission_type(PermissionType.ADMIN)
    @archive.command("prune-media")
    async def archive_prune_media(
        self, event: AstrMessageEvent, days: int = 0
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        result = await self.maintenance.prune_media_now(
            days=days or None,
            trigger="manual",
        )
        if not result.get("ok"):
            yield event.plain_result(f"未清理媒体：{result.get('reason') or result.get('error')}")
            return
        size = int(result.get("bytes", 0)) / 1024 / 1024
        yield event.plain_result(
            f"媒体清理完成：删除 {result.get('removed', 0)} 个文件，"
            f"释放 {size:.2f} MB；保留天数 {result.get('keep_days')}。"
        )

    @permission_type(PermissionType.ADMIN)
    @archive.command("sender")
    async def archive_sender(
        self, event: AstrMessageEvent, keyword: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        target = (keyword or "").strip()
        if not target:
            yield event.plain_result(
                "用法：/archive sender <QQ号或昵称>\n"
                "按 QQ 号归并发送者：同名账号分开显示，改过昵称的账号列出全部历史昵称。"
            )
            return
        result = await self.store.sender_history(target)
        if not result.get("ids"):
            yield event.plain_result(f"未找到发送者：{target}")
            return
        lines = []
        if len(result["ids"]) > 1:
            lines.append(f"「{target}」对应 {len(result['ids'])} 个账号（昵称重名）：")
        for ref in result.get("refs") or []:
            span = ""
            if ref.get("first_ts"):
                span = (
                    f" · {format_ts(float(ref['first_ts']))}"
                    f" ~ {format_ts(float(ref['last_ts']))}"
                )
            lines.append(
                f"{ref.get('label')} · {ref.get('message_count', 0)} 条{span}"
            )
            names = [name for name in (ref.get("names") or []) if name]
            if len(names) > 1:
                lines.append("  昵称历史：" + "、".join(names))
        yield event.plain_result("\n".join(lines))

    @permission_type(PermissionType.ADMIN)
    @archive.command("rebuild-senders")
    async def archive_rebuild_senders(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        result = await self.store.rebuild_sender_registry()
        yield event.plain_result(
            f"发送者身份表已重建：{result.get('senders', 0)} 个账号，"
            f"{result.get('names', 0)} 条昵称记录。"
        )

    @permission_type(PermissionType.ADMIN)
    @archive.command("import")
    async def archive_import(
        self,
        event: AstrMessageEvent,
        path: str,
        group_id: str = "",
        limit: int = 0,
        action: str = "dry-run",
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._initialized:
            yield event.plain_result("LivingArchive 尚未初始化完成")
            return
        apply = str(action).strip().lower() in ("apply", "true", "1", "yes")
        try:
            result = await import_journal(
                self.store,
                path,
                group_id=group_id,
                blacklist=self.policy.blacklist(),
                limit=max(0, int(limit)),
                apply=apply,
            )
        except Exception as exc:
            yield event.plain_result(f"导入失败：{type(exc).__name__}: {exc}")
            return
        if not result.get("ok"):
            yield event.plain_result(f"未导入：{result.get('reason')}")
            return
        yield event.plain_result(
            f"journal 导入{'执行' if apply else '预检'}完成\n"
            f"会话: {result.get('session_id')}\n"
            f"扫描: {result.get('scanned')}，写入: {result.get('imported')}，跳过: {result.get('skipped')}\n"
            + ("窗口未自动重建；需要语义检索时再执行 /archive rebuild-windows（如已实现）。"
               if apply else "这是预检，未写入；加 apply 参数才真正导入。")
        )
