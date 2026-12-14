"""Read-only bridge from LivingMemory memories to raw archive evidence."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


class LivingMemoryBridge:
    def __init__(self, archive_data_dir: str, configured_dir: str = "") -> None:
        self.data_root = Path(archive_data_dir).resolve().parent.parent
        if configured_dir.strip():
            candidate = Path(configured_dir.strip())
            self.lm_dir = candidate if candidate.is_absolute() else self.data_root / candidate
            self.lm_dir = self.lm_dir.resolve()
        else:
            self.lm_dir = self.data_root / "plugin_data" / "astrbot_plugin_livingmemory"
        self.lm_db = self.lm_dir / "livingmemory.db"
        self.lm_conv = self.lm_dir / "conversations.db"

    @property
    def available(self) -> bool:
        return self.lm_db.exists()

    def schema_error(self) -> str:
        if not self.lm_db.exists():
            return f"missing database: {self.lm_db}"
        try:
            conn = sqlite3.connect(f"file:{self.lm_db}?mode=ro", uri=True)
            try:
                cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(documents)")}
            finally:
                conn.close()
            required = {"id", "created_at", "text", "metadata"}
            missing = required - cols
            if missing:
                return f"documents missing columns: {sorted(missing)}"
            if not self.lm_conv.exists():
                return f"missing database: {self.lm_conv}"
            conn = sqlite3.connect(f"file:{self.lm_conv}?mode=ro", uri=True)
            try:
                cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(messages)")}
            finally:
                conn.close()
            required = {"id", "role", "sender_name", "content", "timestamp", "session_id"}
            missing = required - cols
            if missing:
                return f"messages missing columns: {sorted(missing)}"
            return ""
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"

    def _memory_row(self, memory_id: int) -> dict[str, Any] | None:
        if not self.lm_db.exists():
            return None
        conn = sqlite3.connect(f"file:{self.lm_db}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT id, created_at, text, metadata FROM documents WHERE id = ?",
                (int(memory_id),),
            ).fetchone()
            if row is None:
                return None
            metadata = json.loads(row["metadata"] or "{}")
            return {
                "id": int(row["id"]),
                "created_at": str(row["created_at"]),
                "text": row["text"] or "",
                "metadata": metadata,
                "summary": metadata.get("persona_summary") or row["text"] or "",
                "key_facts": metadata.get("key_facts") or [],
                "source_window": metadata.get("source_window") or {},
            }
        finally:
            conn.close()

    def _source_messages(self, window: dict[str, Any]) -> list[dict[str, Any]]:
        session_id = str(window.get("session_id") or "")
        if not session_id or not self.lm_conv.exists():
            return []
        try:
            start = max(0, int(window.get("start_index", 0)))
            end = int(window.get("end_index", start))
        except (TypeError, ValueError):
            return []
        limit = max(0, end - start)
        if limit <= 0:
            return []
        conn = sqlite3.connect(f"file:{self.lm_conv}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT id, role, sender_id, sender_name, content, timestamp
                FROM messages
                WHERE session_id = ?
                ORDER BY id
                LIMIT ? OFFSET ?
                """,
                (session_id, limit, start),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def _archive_matches(
        archive_db: Path, session_id: str, source: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if not session_id or not source or not archive_db.exists():
            return []
        timestamps = [
            float(item["timestamp"])
            for item in source
            if isinstance(item.get("timestamp"), (int, float))
        ]
        if not timestamps:
            return []
        low, high = min(timestamps) - 5, max(timestamps) + 5
        conn = sqlite3.connect(f"file:{archive_db}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT id, role, sender_id, sender_name, content, timestamp
                FROM archive_messages
                WHERE session_id = ? AND timestamp BETWEEN ? AND ?
                ORDER BY timestamp, id
                LIMIT 80
                """,
                (session_id, low, high),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def verify(self, memory_id: int, archive_db: Path) -> dict[str, Any]:
        schema_error = self.schema_error()
        if schema_error:
            return {"ok": False, "error": schema_error, "memory_id": int(memory_id)}
        memory = self._memory_row(memory_id)
        if memory is None:
            return {"ok": False, "error": "memory not found", "memory_id": int(memory_id)}
        window = memory.get("source_window") or {}
        source = self._source_messages(window)
        session_id = str(window.get("session_id") or "")
        archive_rows = self._archive_matches(archive_db, session_id, source)
        source_text = " ".join(str(item.get("content") or "") for item in source)
        summary = str(memory.get("summary") or "")
        facts = [str(item) for item in (memory.get("key_facts") or [])]
        fact_hits = sum(1 for fact in facts if fact and fact in source_text)
        return {
            "ok": True,
            "memory_id": int(memory_id),
            "created_at": memory.get("created_at"),
            "session_id": session_id,
            "summary": summary,
            "key_facts": facts,
            "source_window": window,
            "source_count": len(source),
            "archive_count": len(archive_rows),
            "fact_hits": fact_hits,
            "fact_total": len(facts),
            "source": source,
            "archive": archive_rows,
        }
