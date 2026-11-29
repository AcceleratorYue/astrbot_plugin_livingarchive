"""Import legacy record_group_chat journal.jsonl files into the archive."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .access import is_blacklisted
from .text import dedup_hash


def _parse_time(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _map_role(value: Any) -> str:
    role = str(value or "user").strip().lower()
    if role in ("assistant", "bot", "ai"):
        return "assistant"
    return "user"


def iter_journal(path: str | Path) -> Iterable[dict[str, Any]]:
    with open(path, "r", encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                yield item


async def import_journal(
    store: Any,
    path: str | Path,
    *,
    group_id: str,
    blacklist: tuple[str, ...] | list[str] = (),
    limit: int = 0,
    since: float | None = None,
    until: float | None = None,
    apply: bool = False,
    batch_size: int = 500,
) -> dict[str, Any]:
    """Import a journal; dry-run by default.

    Returns counts. When apply=True inserts messages (BM25 searchable
    immediately); windows are built separately by the caller because a large
    import can create thousands of embedding jobs.
    """
    group_id = str(group_id or "").strip()
    if not group_id:
        raise ValueError("group_id is required")
    session_id = f"napcat:GroupMessage:{group_id}"
    if is_blacklisted(blacklist, session_id, group_id):
        return {"ok": False, "reason": "session is in LivingMemory blacklist", "imported": 0}
    total = 0
    imported = 0
    skipped = 0
    batch: list[dict[str, Any]] = []
    for item in iter_journal(path):
        ts = _parse_time(item.get("timestamp"))
        if ts is None:
            skipped += 1
            continue
        if since is not None and ts < since:
            continue
        if until is not None and ts > until:
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            skipped += 1
            continue
        total += 1
        if limit and total > limit:
            break
        sender_id = str(item.get("sender_id") or "")
        sender_name = str(item.get("sender_display") or item.get("sender") or "")
        role = _map_role(item.get("role"))
        row = {
            "platform": "napcat",
            "session_id": session_id,
            "session_type": "group",
            "group_id": group_id,
            "message_id": "",
            "turn_id": "",
            "role": role,
            "persona_id": "",
            "origin": "journal",
            "sender_id": sender_id,
            "sender_name": sender_name,
            "sender_identity": sender_id or sender_name,
            "content": content[:10000],
            "content_type": "text",
            "reply_to": "",
            "timestamp": ts,
            "captured_at": ts,
            "raw_json": None,
            "dedup_hash": dedup_hash(
                "napcat", session_id, role, "", ts, content, sender_id
            ),
        }
        if apply:
            batch.append(row)
        if len(batch) >= max(1, batch_size):
            imported += len(await store.insert_messages(batch))
            batch.clear()
    if apply and batch:
        imported += len(await store.insert_messages(batch))
    if apply and imported:
        await store.record_import_batch(
            session_id=session_id,
            source_path=str(path),
            scanned=total,
            imported=imported,
            skipped=skipped,
        )
    return {
        "ok": True,
        "session_id": session_id,
        "dry_run": not apply,
        "scanned": total,
        "imported": imported,
        "skipped": skipped,
        "apply": apply,
    }
