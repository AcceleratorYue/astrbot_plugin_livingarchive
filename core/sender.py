"""Stable sender identity helpers.

The archive always stores the platform account id (``sender_id``) and the
message-time display name (``sender_name``).  Display names are unreliable as
identities: two members can share a nickname, and one member can rename at any
time.  Everything user-facing therefore resolves a *canonical sender* (platform
+ ``sender_id``) and treats nicknames as aliases of that identity.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

QQ_ID_RE = re.compile(r"^(?:qq[:_]?)?(\d{4,})$", re.IGNORECASE)
PLATFORM_ID_RE = re.compile(r"^([a-zA-Z0-9_.-]+):(\d{4,})$")

UNKNOWN_SENDER = "未知"


@dataclass(slots=True)
class SenderRef:
    """One canonical sender identity with its known display names."""

    platform: str
    sender_id: str
    display_name: str = ""
    names: list[str] = field(default_factory=list)
    message_count: int = 0
    first_ts: float = 0.0
    last_ts: float = 0.0
    is_bot: bool = False

    @property
    def label(self) -> str:
        return sender_label(self.display_name, self.sender_id, is_bot=self.is_bot)

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "sender_id": self.sender_id,
            "display_name": self.display_name,
            "names": list(self.names),
            "message_count": self.message_count,
            "first_ts": self.first_ts,
            "last_ts": self.last_ts,
            "is_bot": self.is_bot,
            "label": self.label,
        }


@dataclass(slots=True)
class SenderResolution:
    """Result of resolving a user-supplied sender filter/identifier."""

    query: str = ""
    refs: list[SenderRef] = field(default_factory=list)
    matched_by: str = ""  # id | identity | name_exact | name_partial | none
    ambiguous: bool = False

    @property
    def ids(self) -> list[str]:
        return [ref.sender_id for ref in self.refs]

    @property
    def names(self) -> list[str]:
        names: list[str] = []
        for ref in self.refs:
            for name in [ref.display_name, *ref.names]:
                if name and name not in names:
                    names.append(name)
        return names

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "matched_by": self.matched_by,
            "ambiguous": self.ambiguous,
            "ids": self.ids,
            "refs": [ref.to_dict() for ref in self.refs],
        }


def sender_label(
    sender_name: str,
    sender_id: str,
    *,
    is_bot: bool = False,
    max_name_len: int = 32,
) -> str:
    """Render ``昵称（QQ:123）`` for display and LLM prompts."""
    name = str(sender_name or "").strip()
    sid = str(sender_id or "").strip()
    if len(name) > max_name_len:
        name = name[: max_name_len - 1] + "…"
    if is_bot or sid.startswith("bot:"):
        return f"Bot（QQ:{sid[4:] or '?'}）" if sid.startswith("bot:") else "Bot"
    if sid and name:
        return f"{name}（QQ:{sid}）"
    if sid:
        return f"QQ:{sid}"
    return name or UNKNOWN_SENDER


def row_sender_label(row: Any, *, is_bot: bool = False) -> str:
    """Render a label from a DB row / mapping (sqlite Row or dict)."""
    keys = row.keys() if hasattr(row, "keys") else row
    get = (lambda key, default="": row[key] if key in keys else default)
    identity = str(get("sender_identity", "") or "")
    sid = str(get("sender_id", "") or "")
    name = str(get("sender_name", "") or "")
    bot = bool(is_bot) or identity.startswith("bot") or sid.startswith("bot:")
    if bot and not sid.startswith("bot:"):
        return "Bot"
    return sender_label(name, sid, is_bot=bot)


def parse_identifier(text: str) -> tuple[str, str] | None:
    """Parse ``123456`` / ``qq:123456`` / ``aiocqhttp:123456``.

    Returns ``(platform, sender_id)`` with an empty platform when the input is a
    bare numeric id.  Returns ``None`` when the input is not an account id.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    platform_match = PLATFORM_ID_RE.match(raw)
    if platform_match:
        return platform_match.group(1), platform_match.group(2)
    qq_match = QQ_ID_RE.match(raw)
    if qq_match:
        return "", qq_match.group(1)
    return None
