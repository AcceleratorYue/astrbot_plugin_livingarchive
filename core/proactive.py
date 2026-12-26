"""主动发送 / 跨会话工具消息捕获钩子。

背景：AstrBot 的 cron 唤醒（AgentWakeupEvent）与内置 send_message_to_user 工具最终
通过 ``Context.send_message`` → ``platform.send_by_session`` 直达平台适配器，不经过
普通回复流水线的 RespondStage / OnAfterMessageSentEvent；插件（如 voice_reply、
smart_segment）也会在 ``Context.send_message`` 外层改写消息链后分段调用
``platform.send_by_session``。

本模块在各平台**实例**上包装 ``send_by_session``：
1. 捕获所有经平台主动通道发出的消息（cron 问候、模型 send_message_to_user、
   跨会话发送、插件 context.send_message 等），且跨会话目标记到 ``target_session``；
2. 语音/分段插件改写完成后才进入平台发送，这里记录的是实际发出的内容；
3. 普通流水线回复（``event.send`` → 适配器直接发送，不走 ``send_by_session``）不会命中，
   与 ``on_llm_response`` 的 assistant 捕获零重复；
4. 不修改 ``Context.send_message`` 类属性，避免干扰 AstrNa / smart_segment /
   voice_reply 的多层包装链。
"""

from __future__ import annotations

import time
import weakref
from typing import Any

_WRAPPER_MARK = "_livingarchive_outbound_capture"


class ChainMessageView:
    """为 text/media 辅助函数提供与 event 相同的 ``get_messages`` 接口。"""

    def __init__(self, components: list[Any], plain_text: str = "") -> None:
        self._components = list(components)
        self.message_str = str(plain_text or "")

    def get_messages(self) -> list[Any]:
        return self._components


def summarize_chain(message_chain: Any) -> tuple[list[Any], str, str]:
    """同步快照消息链组件、纯文本与引用目标（在任何 await 之前调用）。"""
    components = list(getattr(message_chain, "chain", None) or [])
    try:
        plain = str(message_chain.get_plain_text() or "").strip()
    except Exception:
        plain = ""
    reply_to = ""
    try:
        for comp in components:
            if comp.__class__.__name__ == "Reply":
                reply_to = str(getattr(comp, "id", "") or "")
                break
    except Exception:
        reply_to = ""
    return components, plain, reply_to


def resolve_bot_self_id(platform_obj: Any, umo: str) -> str:
    """尽力解析平台 Bot 自身账号 ID（用于 sender_id，与普通 assistant 行对齐）。"""
    try:
        from astrbot.core.platform.astr_message_event import current_message_event

        event = current_message_event.get()
        if event is not None:
            self_id = str(event.get_self_id() or "").strip()
            if self_id and self_id.lower() != "astrbot":
                platform_meta = platform_obj.meta()
                plat_id = str(getattr(platform_meta, "id", "") or "")
                event_plat = str(event.get_platform_id() or "")
                if not event_plat or not plat_id or event_plat == plat_id:
                    return self_id
    except Exception:
        pass

    bot = getattr(platform_obj, "bot", None)
    clients = getattr(bot, "_wsr_api_clients", None)
    if isinstance(clients, dict) and clients:
        first_key = next(iter(clients.keys()), "")
        if str(first_key or "").strip():
            return str(first_key).strip()
    for holder in (bot, platform_obj):
        if holder is None:
            continue
        value = getattr(holder, "self_id", "")
        text = str(value or "").strip()
        if text:
            return text
    return ""


class ProactiveSendCapture:
    """管理 ``platform.send_by_session`` 实例级包装与卸载。"""

    def __init__(self, plugin: Any, interval_seconds: float = 30.0) -> None:
        self.plugin = plugin
        self.interval_seconds = float(interval_seconds)
        self._last_scan = 0.0
        # id(platform) -> (weakref(platform), original_bound, wrapper_func)
        self._hooks: dict[int, tuple[weakref.ref, Any, Any]] = {}

    @property
    def installed_count(self) -> int:
        return len(self._hooks)

    def ensure_installed(self, *, force: bool = False) -> int:
        now = time.monotonic()
        if not force and now - self._last_scan < self.interval_seconds:
            return len(self._hooks)
        self._last_scan = now
        platforms: list[Any] = []
        try:
            manager = getattr(self.plugin.context, "platform_manager", None)
            if manager is not None:
                platforms = list(getattr(manager, "platform_insts", None) or manager.get_insts() or [])
        except Exception:
            platforms = []
        live_ids: set[int] = set()
        for platform_obj in platforms:
            key = id(platform_obj)
            live_ids.add(key)
            current = getattr(platform_obj, "send_by_session", None)
            if not callable(current):
                continue
            if getattr(current, _WRAPPER_MARK, False) is True and self._is_ours(current):
                if key not in self._hooks:
                    # 已属于本实例的标记但字典缺失（不应发生），保守跳过
                    continue
                continue
            if key in self._hooks:
                continue
            self._wrap_one(platform_obj, current)
        # 清理已被平台管理器移除的旧实例
        for key in list(self._hooks.keys()):
            ref = self._hooks[key][0]
            if ref() is None or key not in live_ids:
                self._unhook_key(key)
        return len(self._hooks)

    def _is_ours(self, func: Any) -> bool:
        for _, _, wrapper in self._hooks.values():
            if wrapper is func:
                return True
        return False

    def _wrap_one(self, platform_obj: Any, original: Any) -> None:
        plugin_ref = weakref.ref(self.plugin)

        async def _wrapped(session: Any, message_chain: Any) -> Any:
            plugin = plugin_ref()
            if plugin is None:
                return await original(session, message_chain)
            capture_enabled = False
            try:
                capture_enabled = bool(plugin._outbound_capture_enabled())
            except Exception:
                capture_enabled = False
            if not capture_enabled:
                return await original(session, message_chain)

            components, plain_text, reply_to = summarize_chain(message_chain)
            result = await original(session, message_chain)
            if result is not False and components and hasattr(plugin, "_schedule_outbound_capture"):
                try:
                    plugin._schedule_outbound_capture(
                        platform_obj=platform_obj,
                        session=session,
                        components=components,
                        plain_text=plain_text,
                        reply_to=reply_to,
                    )
                except Exception:
                    pass
            return result

        setattr(_wrapped, _WRAPPER_MARK, True)
        try:
            platform_obj.send_by_session = _wrapped
        except Exception:
            return
        self._hooks[id(platform_obj)] = (weakref.ref(platform_obj), original, _wrapped)

    def _unhook_key(self, key: int) -> None:
        entry = self._hooks.pop(key, None)
        if entry is None:
            return
        ref, original, wrapper = entry
        platform_obj = ref()
        if platform_obj is not None and getattr(platform_obj, "send_by_session", None) is wrapper:
            try:
                platform_obj.send_by_session = original
            except Exception:
                pass

    def uninstall(self) -> None:
        for key in list(self._hooks.keys()):
            self._unhook_key(key)


_EVENT_HOOK_EXTRA = "_archive_pipeline_send_hook_installed"


def install_pipeline_send_hook(plugin: Any, event: Any) -> bool:
    """在事件实例上包装 ``event.send``，捕获普通流水线实际发出的消息链。

    为什么挂在 ``event.send``：
    - ``send_meme`` 工具、meme_manager 的 ``after_message_sent`` 补发表情都直接调
      ``event.send``，不经过 ``Context.send_message`` / ``platform.send_by_session``；
    - 普通回复的 ``on_llm_response`` 拿到的是装饰前文本（不含后续 ``on_decorating_result``
      追加的表情包，且含未剥离的标签），而 ``event.send`` 的入参才是最终实际发出的链；
    - 只记录 ``await original`` 成功后的链，被发送前拦截/发送失败的消息不会入库。

    ``AgentWakeupEvent.send`` 内部走 ``context_obj.send_message``（已由平台 ``send_by_session``
    钩子覆盖），这里跳过以避免重复。
    """
    if event is None or getattr(event, "event_kind", "") == "agent_wakeup":
        return False
    try:
        get_extra = getattr(event, "get_extra", None)
        if callable(get_extra) and get_extra(_EVENT_HOOK_EXTRA, False):
            return True
        original_send = getattr(event, "send", None)
        if not callable(original_send):
            return False
        import weakref

        plugin_ref = weakref.ref(plugin)

        async def _wrapped_pipeline_send(message: Any, *args: Any, **kwargs: Any) -> Any:
            result = await original_send(message, *args, **kwargs)
            plugin_obj = plugin_ref()
            if plugin_obj is not None:
                try:
                    plugin_obj._schedule_pipeline_send_capture(event, message)
                except Exception:
                    pass
            return result

        event.send = _wrapped_pipeline_send
        if callable(getattr(event, "set_extra", None)):
            event.set_extra(_EVENT_HOOK_EXTRA, True)
        return True
    except Exception:
        return False
