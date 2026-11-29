"""LivingMemory policy bridge: scope mode, blacklist and identity aliases."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class LMPolicy:
    mode: str = "session"
    blacklist: tuple[str, ...] = ()
    ignore_platform: bool = False
    aliases: dict[str, str] = field(default_factory=dict)
    isolated_sessions: tuple[str, ...] = ()
    use_persona_filtering: bool = True
    use_session_filtering: bool = True
    loaded_at: float = 0.0
    source_path: str = ""

    def is_blacklisted(self, session_id: str, group_id: str = "") -> bool:
        return is_blacklisted(self.blacklist, session_id, group_id)

    def is_isolated(self, session_id: str) -> bool:
        return bool(session_id) and session_id in set(self.isolated_sessions)

    def identity(self, platform: str, sender_id: str, sender_name: str = "") -> str:
        return resolve_identity(
            platform,
            sender_id,
            sender_name,
            self.aliases,
            self.ignore_platform,
        )


class PolicyManager:
    """Read LivingMemory's config without importing its internals.

    The archive follows the host plugin's *effective* memory policy:
    group blacklist and memory_scope_mode. The file is small and only
    re-read when its mtime changes (with a 30s fallback).
    """

    def __init__(self, plugin_data_dir: str, *, follow_scope: bool = True) -> None:
        data_root = Path(plugin_data_dir).resolve().parent.parent
        self.config_path = data_root / "config" / "astrbot_plugin_livingmemory_config.json"
        self.follow_scope = follow_scope
        self._policy = LMPolicy(source_path=str(self.config_path))
        self._last_check = 0.0

    def get(self) -> LMPolicy:
        now = time.time()
        if now - self._last_check < 5:
            return self._policy
        self._last_check = now
        try:
            mtime = os.path.getmtime(self.config_path)
        except OSError:
            return self._policy
        if mtime == self._policy.loaded_at:
            return self._policy
        try:
            with open(self.config_path, "r", encoding="utf-8-sig") as fh:
                raw = json.load(fh)
        except Exception:
            return self._policy
        self._policy = self._parse(raw, mtime)
        return self._policy

    def _parse(self, raw: Any, mtime: float) -> LMPolicy:
        filtering = raw.get("filtering_settings", {}) if isinstance(raw, dict) else {}
        access = raw.get("access_control", {}) if isinstance(raw, dict) else {}
        mode = str(filtering.get("memory_scope_mode") or "session").strip().lower()
        if mode not in ("legacy", "session", "user", "global"):
            mode = "session"
        if not self.follow_scope:
            mode = "session"
        blacklist = tuple(
            str(item).strip()
            for item in parse_value_list(filtering.get("group_blacklist"))
            if str(item).strip()
        )
        ignore_platform = bool(filtering.get("user_scope_ignore_platform", False))
        isolated = tuple(
            str(item).strip()
            for item in parse_value_list(filtering.get("isolated_sessions"))
            if str(item).strip()
        )
        use_persona_filtering = bool(filtering.get("use_persona_filtering", True))
        use_session_filtering = bool(filtering.get("use_session_filtering", True))
        aliases = parse_identity_aliases(access.get("identity_aliases"))
        return LMPolicy(
            mode=mode,
            blacklist=blacklist,
            ignore_platform=ignore_platform,
            aliases=aliases,
            isolated_sessions=isolated,
            use_persona_filtering=use_persona_filtering,
            use_session_filtering=use_session_filtering,
            loaded_at=mtime,
            source_path=str(self.config_path),
        )

    def mode(self) -> str:
        return self.get().mode

    def blacklist(self) -> tuple[str, ...]:
        return self.get().blacklist

    def is_blacklisted(self, session_id: str, group_id: str = "") -> bool:
        return is_blacklisted(self.get().blacklist, session_id, group_id)

    def identity(self, platform: str, sender_id: str, sender_name: str = "") -> str:
        policy = self.get()
        return resolve_identity(
            platform,
            sender_id,
            sender_name,
            policy.aliases,
            policy.ignore_platform,
        )


def parse_value_list(value: Any) -> list[str]:
    """Parse a config value that may be a string, list, or tuple."""
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in re.split(r"[,;\n]", value) if item.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()] if str(value).strip() else []


def parse_identity_aliases(value: Any) -> dict[str, str]:
    """Parse LM's identity_aliases (dict / list / 'a=b' text / JSON text)."""
    result: dict[str, str] = {}
    if not value:
        return result
    items: list[Any] = []
    if isinstance(value, dict):
        for key, target in value.items():
            items.append((key, target))
    elif isinstance(value, (list, tuple)):
        items.extend(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return result
        if text.startswith("{") or text.startswith("["):
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                for key, target in parsed.items():
                    items.append((key, target))
            elif isinstance(parsed, list):
                items.extend(parsed)
        else:
            for chunk in text.replace("\n", ",").replace(";", ",").split(","):
                if "=" in chunk:
                    items.append(chunk)
    else:
        return result

    for item in items:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            source, target = item
        elif isinstance(item, str) and "=" in item:
            source, target = item.split("=", 1)
        else:
            continue
        source = str(source).strip().casefold()
        target = str(target).strip()
        if source and target:
            result[source] = target
    return result


def resolve_identity(
    platform: str,
    sender_id: str,
    sender_name: str,
    aliases: dict[str, str],
    ignore_platform: bool,
) -> str:
    platform = (platform or "").casefold()
    sender_id = str(sender_id or "").strip()
    sender_name = str(sender_name or "").strip()
    candidates = []
    if platform and sender_id:
        candidates.append(f"{platform}:{sender_id}".casefold())
    if sender_id:
        candidates.append(sender_id.casefold())
    if sender_name:
        candidates.append(sender_name.casefold())
    for candidate in candidates:
        if candidate in aliases:
            return aliases[candidate]
    # For user-mode identity matching, the platform segment is only kept when
    # LM's user_scope_ignore_platform is disabled.
    if sender_id:
        return sender_id if not ignore_platform else sender_id
    return sender_name


def is_blacklisted(blacklist: tuple[str, ...] | list[str], session_id: str, group_id: str = "") -> bool:
    if not blacklist:
        return False
    blocked = {str(item).casefold() for item in blacklist if str(item).strip()}
    if not blocked:
        return False
    group = str(group_id or "").casefold()
    session = str(session_id or "").casefold()
    if group and group in blocked:
        return True
    if not session:
        return False
    if session in blocked:
        return True
    return any(
        session.startswith(f"{entry}:") or session.endswith(f":{entry}")
        for entry in blocked
    )
