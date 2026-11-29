"""Resolve the current persona using the same precedence as LivingMemory."""

from __future__ import annotations

import time
from typing import Any

from astrbot.api import sp


_CACHE: dict[str, tuple[float, str | None]] = {}
_TTL = 30.0


async def resolve_persona_id(context: Any, event: Any) -> str | None:
    """Resolve session persona via session config, conversation, then default."""
    try:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
    except Exception:
        return None
    if not umo:
        return None
    now = time.time()
    cached = _CACHE.get(umo)
    if cached and now - cached[0] < _TTL:
        return cached[1]
    persona_id: str | None = None
    try:
        session_config = await sp.get_async(
            scope="umo",
            scope_id=umo,
            key="session_service_config",
            default={},
        )
        if isinstance(session_config, dict):
            value = session_config.get("persona_id")
            if value:
                persona_id = str(value)
    except Exception:
        pass

    if persona_id is None:
        try:
            conversation_manager = getattr(context, "conversation_manager", None)
            if conversation_manager is not None:
                cid = await conversation_manager.get_curr_conversation_id(umo)
                if cid:
                    conversation = await conversation_manager.get_conversation(umo, cid)
                    value = getattr(conversation, "persona_id", None)
                    if value == "[%None]":
                        persona_id = None
                        _CACHE[umo] = (now, None)
                        return None
                    if value:
                        persona_id = str(value)
        except Exception:
            pass

    if persona_id is None:
        try:
            persona_manager = getattr(context, "persona_manager", None)
            if persona_manager is not None:
                default = await persona_manager.get_default_persona_v3(umo=umo)
                if default:
                    if isinstance(default, dict):
                        name = default.get("name")
                    else:
                        name = getattr(default, "name", None)
                    persona_id = str(name or "") or None
        except Exception:
            pass
    _CACHE[umo] = (now, persona_id)
    return persona_id


def invalidate_persona_cache(session_id: str | None = None) -> None:
    if session_id:
        _CACHE.pop(session_id, None)
    else:
        _CACHE.clear()
