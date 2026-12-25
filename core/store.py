"""SQLite storage for LivingArchive: messages, windows, FTS, audit."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

import aiosqlite

from .sender import (
    SenderRef,
    SenderResolution,
    parse_identifier,
)
from .text import fts_index_text, fts_match_query


SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL,
    session_type TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    turn_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    persona_id TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'live',
    sender_id TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    sender_identity TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'text',
    reply_to TEXT NOT NULL DEFAULT '',
    timestamp REAL NOT NULL,
    captured_at REAL NOT NULL,
    raw_json BLOB,
    media_json TEXT NOT NULL DEFAULT '[]',
    dedup_hash TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_archive_session_time
    ON archive_messages(session_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_archive_sender
    ON archive_messages(sender_identity, timestamp);
CREATE INDEX IF NOT EXISTS idx_archive_message_id
    ON archive_messages(platform, message_id);
CREATE INDEX IF NOT EXISTS idx_archive_sender_account
    ON archive_messages(platform, sender_id, timestamp);

CREATE TABLE IF NOT EXISTS archive_sessions (
    session_id TEXT PRIMARY KEY,
    session_type TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '',
    first_ts REAL NOT NULL DEFAULT 0,
    last_ts REAL NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS archive_participants (
    session_id TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT '',
    identity TEXT NOT NULL,
    first_ts REAL NOT NULL DEFAULT 0,
    last_ts REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, platform, identity)
);
CREATE INDEX IF NOT EXISTS idx_archive_participant_identity
    ON archive_participants(identity, platform);

CREATE TABLE IF NOT EXISTS archive_windows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    start_msg_id INTEGER NOT NULL,
    end_msg_id INTEGER NOT NULL,
    start_ts REAL NOT NULL DEFAULT 0,
    end_ts REAL NOT NULL DEFAULT 0,
    window_text TEXT NOT NULL,
    embedding BLOB,
    embed_model TEXT NOT NULL DEFAULT '',
    embed_dim INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    UNIQUE(session_id, start_msg_id, end_msg_id)
);
CREATE INDEX IF NOT EXISTS idx_archive_window_status
    ON archive_windows(status, id);
CREATE INDEX IF NOT EXISTS idx_archive_window_session
    ON archive_windows(session_id, end_msg_id);

CREATE TABLE IF NOT EXISTS archive_tool_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    viewer_identity TEXT NOT NULL DEFAULT '',
    current_session TEXT NOT NULL DEFAULT '',
    scope_mode TEXT NOT NULL DEFAULT '',
    cross_session INTEGER NOT NULL DEFAULT 0,
    query_hash TEXT NOT NULL DEFAULT '',
    query_text TEXT NOT NULL DEFAULT '',
    result_count INTEGER NOT NULL DEFAULT 0,
    latency_ms REAL NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_archive_audit_ts ON archive_tool_audit(ts);

CREATE TABLE IF NOT EXISTS archive_import_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    imported_at REAL NOT NULL,
    session_id TEXT NOT NULL,
    source_path TEXT NOT NULL DEFAULT '',
    scanned INTEGER NOT NULL DEFAULT 0,
    imported INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS archive_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

-- Canonical sender registry: one row per platform account. Nicknames are
-- display aliases only; account ids are the stable identity.
CREATE TABLE IF NOT EXISTS archive_senders (
    platform TEXT NOT NULL DEFAULT '',
    sender_id TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    first_ts REAL NOT NULL DEFAULT 0,
    last_ts REAL NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    is_bot INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (platform, sender_id)
);
CREATE INDEX IF NOT EXISTS idx_archive_senders_last
    ON archive_senders(last_ts);
CREATE INDEX IF NOT EXISTS idx_archive_senders_count
    ON archive_senders(message_count);

-- Every nickname an account has used, with the time span it was seen.
CREATE TABLE IF NOT EXISTS archive_sender_names (
    platform TEXT NOT NULL DEFAULT '',
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    first_ts REAL NOT NULL DEFAULT 0,
    last_ts REAL NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (platform, sender_id, sender_name)
);
CREATE INDEX IF NOT EXISTS idx_archive_sender_names_name
    ON archive_sender_names(sender_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_archive_sender_names_id
    ON archive_sender_names(platform, sender_id);

CREATE VIRTUAL TABLE IF NOT EXISTS archive_fts USING fts5(
    fts_text,
    sender_name,
    tokenize = 'unicode61'
);
"""


class ArchiveStore:
    SCHEMA_VERSION = 4

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(self.db_path))
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.executescript(SCHEMA)
        await self._apply_migrations(conn)
        await conn.commit()
        self._conn = conn

    async def _apply_migrations(self, conn: aiosqlite.Connection) -> None:
        row = await (await conn.execute("PRAGMA user_version")).fetchone()
        current = int(row[0]) if row else 0
        migrations = (
            (1, self._migrate_v1),
            (2, self._migrate_v2),
            (3, self._migrate_v3),
            (4, self._migrate_v4),
        )
        for version, migration in migrations:
            if current < version:
                await migration(conn)
                await conn.execute(f"PRAGMA user_version = {version}")
                current = version

    @staticmethod
    async def _migrate_v1(conn: aiosqlite.Connection) -> None:
        cols = await (await conn.execute("PRAGMA table_info(archive_messages)")).fetchall()
        if not any(str(col["name"]) == "persona_id" for col in cols):
            await conn.execute(
                "ALTER TABLE archive_messages ADD COLUMN persona_id TEXT NOT NULL DEFAULT ''"
            )

    @staticmethod
    async def _migrate_v2(conn: aiosqlite.Connection) -> None:
        cols = await (await conn.execute("PRAGMA table_info(archive_messages)")).fetchall()
        if not any(str(col["name"]) == "origin" for col in cols):
            await conn.execute(
                "ALTER TABLE archive_messages ADD COLUMN origin TEXT NOT NULL DEFAULT 'live'"
            )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_archive_origin ON archive_messages(origin)"
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS archive_import_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                imported_at REAL NOT NULL,
                session_id TEXT NOT NULL,
                source_path TEXT NOT NULL DEFAULT '',
                scanned INTEGER NOT NULL DEFAULT 0,
                imported INTEGER NOT NULL DEFAULT 0,
                skipped INTEGER NOT NULL DEFAULT 0
            )
            """
        )

    @staticmethod
    async def _migrate_v3(conn: aiosqlite.Connection) -> None:
        """Persist locally saved media metadata alongside each message."""
        cols = await (await conn.execute("PRAGMA table_info(archive_messages)")).fetchall()
        if not any(str(col["name"]) == "media_json" for col in cols):
            await conn.execute(
                "ALTER TABLE archive_messages ADD COLUMN media_json TEXT NOT NULL DEFAULT '[]'"
            )

    @staticmethod
    async def _migrate_v4(conn: aiosqlite.Connection) -> None:
        """Build the canonical sender registry from existing messages.

        Stored data already carries ``sender_id``/``sender_name``; this migration
        only materialises the account-level identity (plus its nickname history)
        so filters and statistics stop relying on the nickname alone.
        """
        await ArchiveStore._rebuild_sender_registry(conn)

    @staticmethod
    async def _rebuild_sender_registry(conn: aiosqlite.Connection) -> dict[str, int]:
        """Rebuild both sender tables from ``archive_messages`` (idempotent)."""
        await conn.execute("DELETE FROM archive_senders")
        await conn.execute("DELETE FROM archive_sender_names")
        await conn.execute(
            """
            INSERT INTO archive_senders
                (platform, sender_id, display_name, first_ts, last_ts, message_count, is_bot)
            SELECT m.platform,
                   m.sender_id,
                   '',
                   MIN(m.timestamp),
                   MAX(m.timestamp),
                   COUNT(*),
                   CASE WHEN MAX(CASE WHEN m.sender_identity LIKE 'bot%' THEN 1 ELSE 0 END) = 1
                        THEN 1 ELSE 0 END
            FROM archive_messages m
            WHERE m.sender_id <> ''
            GROUP BY m.platform, m.sender_id
            """
        )
        await conn.execute(
            """
            INSERT INTO archive_sender_names
                (platform, sender_id, sender_name, first_ts, last_ts, message_count)
            SELECT m.platform,
                   m.sender_id,
                   m.sender_name,
                   MIN(m.timestamp),
                   MAX(m.timestamp),
                   COUNT(*)
            FROM archive_messages m
            WHERE m.sender_id <> '' AND m.sender_name <> ''
            GROUP BY m.platform, m.sender_id, m.sender_name
            """
        )
        # Latest nickname wins as the display name; ties keep the busiest one.
        await conn.execute(
            """
            UPDATE archive_senders SET display_name = COALESCE((
                SELECT n.sender_name
                FROM archive_sender_names n
                WHERE n.platform = archive_senders.platform
                  AND n.sender_id = archive_senders.sender_id
                ORDER BY n.last_ts DESC, n.message_count DESC
                LIMIT 1
            ), '')
            """
        )
        senders = await (
            await conn.execute("SELECT COUNT(*) FROM archive_senders")
        ).fetchone()
        names = await (
            await conn.execute("SELECT COUNT(*) FROM archive_sender_names")
        ).fetchone()
        return {"senders": int(senders[0]) if senders else 0, "names": int(names[0]) if names else 0}

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.commit()
            await self._conn.close()
            self._conn = None

    @property
    def connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("archive store is not open")
        return self._conn

    async def insert_messages(self, rows: Iterable[dict[str, Any]]) -> list[int]:
        """Insert message rows, skip duplicates, index them in FTS.

        Also maintains the canonical sender registry so identity lookups never
        depend on the nickname that happened to be current at capture time.

        Returns the newly inserted message ids.
        """
        inserted: list[int] = []
        sender_agg: dict[tuple[str, str], dict[str, Any]] = {}
        name_agg: dict[tuple[str, str, str], dict[str, Any]] = {}
        async with self._lock:
            conn = self.connection
            await conn.execute("BEGIN")
            try:
                for row in rows:
                    cursor = await conn.execute(
                        """
                        INSERT OR IGNORE INTO archive_messages (
                            platform, session_id, session_type, group_id,
                            message_id, turn_id, role, persona_id, origin, sender_id, sender_name,
                            sender_identity, content, content_type, reply_to,
                            timestamp, captured_at, raw_json, media_json, dedup_hash
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            row.get("platform", ""),
                            row.get("session_id", ""),
                            row.get("session_type", ""),
                            row.get("group_id", ""),
                            row.get("message_id", ""),
                            row.get("turn_id", ""),
                            row.get("role", "user"),
                            row.get("persona_id", ""),
                            row.get("origin", "live"),
                            row.get("sender_id", ""),
                            row.get("sender_name", ""),
                            row.get("sender_identity", ""),
                            row.get("content", ""),
                            row.get("content_type", "text"),
                            row.get("reply_to", ""),
                            float(row.get("timestamp", time.time())),
                            float(row.get("captured_at", time.time())),
                            row.get("raw_json"),
                            row.get("media_json", "[]"),
                            row["dedup_hash"],
                        ),
                    )
                    if cursor.rowcount <= 0:
                        continue
                    message_id = int(cursor.lastrowid)
                    inserted.append(message_id)
                    await conn.execute(
                        "INSERT INTO archive_fts(rowid, fts_text, sender_name) VALUES (?, ?, ?)",
                        (
                            message_id,
                            fts_index_text(
                                row.get("content", ""),
                                row.get("sender_name", ""),
                                row.get("sender_id", ""),
                            ),
                            row.get("sender_name", ""),
                        ),
                    )
                    await self._upsert_session(conn, row)
                    sid = str(row.get("sender_id", "") or "")
                    if sid:
                        ts = float(row.get("timestamp", time.time()))
                        platform_key = str(row.get("platform", "") or "")
                        sender_name = str(row.get("sender_name", "") or "")
                        is_bot = (
                            1
                            if str(row.get("sender_identity", "") or "").startswith("bot")
                            else 0
                        )
                        agg = sender_agg.setdefault(
                            (platform_key, sid),
                            {
                                "name": "",
                                "name_ts": -1.0,
                                "first": ts,
                                "last": ts,
                                "count": 0,
                                "bot": 0,
                            },
                        )
                        agg["count"] += 1
                        agg["first"] = min(agg["first"], ts)
                        agg["last"] = max(agg["last"], ts)
                        agg["bot"] = max(agg["bot"], is_bot)
                        if sender_name and ts >= agg["name_ts"]:
                            agg["name"] = sender_name
                            agg["name_ts"] = ts
                        if sender_name and row.get("role") == "user":
                            name_agg_entry = name_agg.setdefault(
                                (platform_key, sid, sender_name),
                                {"first": ts, "last": ts, "count": 0},
                            )
                            name_agg_entry["count"] += 1
                            name_agg_entry["first"] = min(name_agg_entry["first"], ts)
                            name_agg_entry["last"] = max(name_agg_entry["last"], ts)
                    if row.get("role") == "user" and row.get("sender_identity"):
                        await conn.execute(
                            """
                            INSERT INTO archive_participants
                                (session_id, platform, identity, first_ts, last_ts)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(session_id, platform, identity) DO UPDATE SET
                                last_ts = excluded.last_ts
                            """,
                            (
                                row.get("session_id", ""),
                                row.get("platform", ""),
                                row.get("sender_identity", ""),
                                float(row.get("timestamp", time.time())),
                                float(row.get("timestamp", time.time())),
                            ),
                        )
                await self._flush_sender_registry(conn, sender_agg, name_agg)
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return inserted

    @staticmethod
    async def _flush_sender_registry(
        conn: aiosqlite.Connection,
        senders: dict[tuple[str, str], dict[str, Any]],
        names: dict[tuple[str, str, str], dict[str, Any]],
    ) -> None:
        """Upsert this batch's sender identity and nickname history aggregates."""
        for (platform, sender_id), agg in senders.items():
            await conn.execute(
                """
                INSERT INTO archive_senders
                    (platform, sender_id, display_name, first_ts, last_ts, message_count, is_bot)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(platform, sender_id) DO UPDATE SET
                    first_ts = MIN(archive_senders.first_ts, excluded.first_ts),
                    last_ts = MAX(archive_senders.last_ts, excluded.last_ts),
                    message_count = archive_senders.message_count + excluded.message_count,
                    is_bot = MAX(archive_senders.is_bot, excluded.is_bot),
                    display_name = CASE
                        WHEN excluded.last_ts >= archive_senders.last_ts
                             AND excluded.display_name <> ''
                        THEN excluded.display_name
                        ELSE archive_senders.display_name
                    END
                """,
                (
                    platform,
                    sender_id,
                    str(agg.get("name") or ""),
                    float(agg.get("first") or 0.0),
                    float(agg.get("last") or 0.0),
                    int(agg.get("count") or 0),
                    int(agg.get("bot") or 0),
                ),
            )
        for (platform, sender_id, sender_name), agg in names.items():
            await conn.execute(
                """
                INSERT INTO archive_sender_names
                    (platform, sender_id, sender_name, first_ts, last_ts, message_count)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(platform, sender_id, sender_name) DO UPDATE SET
                    first_ts = MIN(archive_sender_names.first_ts, excluded.first_ts),
                    last_ts = MAX(archive_sender_names.last_ts, excluded.last_ts),
                    message_count = archive_sender_names.message_count + excluded.message_count
                """,
                (
                    platform,
                    sender_id,
                    sender_name,
                    float(agg.get("first") or 0.0),
                    float(agg.get("last") or 0.0),
                    int(agg.get("count") or 0),
                ),
            )

    async def rebuild_sender_registry(self) -> dict[str, int]:
        """Rebuild the sender identity tables from scratch (admin/maintenance)."""
        async with self._lock:
            result = await self._rebuild_sender_registry(self.connection)
            await self.connection.commit()
            return result

    async def _sender_refs(
        self,
        ids: list[str],
        *,
        platform: str = "",
    ) -> list[SenderRef]:
        """Load registry rows (plus nickname history) for canonical ids."""
        ids = [str(item) for item in ids if str(item).strip()]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        params: list[Any] = list(ids)
        sql = f"SELECT * FROM archive_senders WHERE sender_id IN ({placeholders})"
        if platform:
            sql += " AND platform = ?"
            params.append(platform)
        refs: dict[str, SenderRef] = {}
        for row in await (await self.connection.execute(sql, params)).fetchall():
            ref = SenderRef(
                platform=str(row["platform"] or ""),
                sender_id=str(row["sender_id"] or ""),
                display_name=str(row["display_name"] or ""),
                message_count=int(row["message_count"] or 0),
                first_ts=float(row["first_ts"] or 0.0),
                last_ts=float(row["last_ts"] or 0.0),
                is_bot=bool(row["is_bot"]),
            )
            refs[ref.sender_id] = ref
        if refs:
            names_sql = (
                "SELECT sender_id, sender_name FROM archive_sender_names "
                f"WHERE sender_id IN ({placeholders})"
            )
            names_params: list[Any] = list(refs)
            if platform:
                names_sql += " AND platform = ?"
                names_params.append(platform)
            names_sql += " ORDER BY last_ts DESC"
            for row in await (
                await self.connection.execute(names_sql, names_params)
            ).fetchall():
                ref = refs.get(str(row["sender_id"] or ""))
                name = str(row["sender_name"] or "")
                if ref is not None and name and name not in ref.names:
                    ref.names.append(name)
        # Keep order stable with the requested ids.
        return [refs[sid] for sid in ids if sid in refs]

    async def resolve_sender(
        self,
        text: str,
        *,
        platform: str = "",
        limit: int = 50,
    ) -> SenderResolution:
        """Resolve an id / nickname / historical nickname to canonical senders.

        Nicknames are matched exactly first (including retired ones) and only
        then by substring, so renaming never splits a person's history.  When a
        nickname is shared by several accounts the resolution is marked
        ``ambiguous`` and all matching accounts are returned.
        """
        raw = str(text or "").strip()
        resolution = SenderResolution(query=raw)
        if not raw:
            return resolution

        parsed = parse_identifier(raw)
        if parsed is not None:
            parsed_platform, sender_id = parsed
            refs = await self._sender_refs([sender_id], platform=platform or parsed_platform)
            if not refs:
                refs = [SenderRef(platform=platform or parsed_platform, sender_id=sender_id)]
            resolution.refs = refs
            resolution.matched_by = "identity" if parsed_platform else "id"
            resolution.ambiguous = len(refs) > 1
            return resolution

        from .text import escape_like

        pattern = f"%{escape_like(raw)}%"
        async with self._lock:
            exact_rows = await (
                await self.connection.execute(
                    """
                    SELECT sender_id, SUM(message_count) AS count
                    FROM archive_sender_names
                    WHERE sender_name = ? COLLATE NOCASE
                    GROUP BY sender_id
                    ORDER BY count DESC
                    LIMIT ?
                    """,
                    (raw, max(1, int(limit))),
                )
            ).fetchall()
            matched_by = "name_exact"
            rows = exact_rows
            if not rows:
                matched_by = "name_partial"
                rows = await (
                    await self.connection.execute(
                        """
                        SELECT sender_id, SUM(message_count) AS count
                        FROM archive_sender_names
                        WHERE sender_name LIKE ? ESCAPE '\\'
                        GROUP BY sender_id
                        ORDER BY count DESC
                        LIMIT ?
                        """,
                        (pattern, max(1, int(limit))),
                    )
                ).fetchall()
            if not rows:
                # Legacy/importer rows that predate the registry.
                rows = await (
                    await self.connection.execute(
                        """
                        SELECT sender_id, COUNT(*) AS count
                        FROM archive_messages
                        WHERE sender_id <> '' AND sender_name LIKE ? ESCAPE '\\'
                        GROUP BY sender_id
                        ORDER BY count DESC
                        LIMIT ?
                        """,
                        (pattern, max(1, int(limit))),
                    )
                ).fetchall()
        ids = [str(row["sender_id"] or "") for row in rows if str(row["sender_id"] or "")]
        if not ids:
            resolution.matched_by = "none"
            return resolution
        refs = await self._sender_refs(ids, platform=platform)
        known = {ref.sender_id for ref in refs}
        for sid in ids:
            if sid not in known:
                refs.append(SenderRef(platform=platform, sender_id=sid))
        resolution.refs = refs
        resolution.matched_by = matched_by
        resolution.ambiguous = len({ref.sender_id for ref in refs}) > 1
        return resolution

    @staticmethod
    def sender_sql_clause(
        resolution: SenderResolution | None,
        *,
        prefix: str = "",
    ) -> tuple[str, list[Any]]:
        """Return a SQL clause matching every canonical id of a resolution."""
        if resolution is None or not resolution.ids:
            return "", []
        column = f"{prefix}sender_id" if prefix else "sender_id"
        placeholders = ",".join("?" for _ in resolution.ids)
        return f"({column} IN ({placeholders}))", list(resolution.ids)

    async def sender_directory(
        self,
        query: str = "",
        *,
        limit: int = 50,
        include_bots: bool = False,
    ) -> list[dict[str, Any]]:
        """List canonical senders for dashboard autocomplete / identity view."""
        text = str(query or "").strip()
        limit = max(1, min(200, int(limit)))
        sql = "SELECT * FROM archive_senders WHERE 1=1"
        params: list[Any] = []
        if not include_bots:
            sql += " AND is_bot = 0"
        if text:
            pattern = f"%{text}%"
            sql += " AND (sender_id LIKE ? OR display_name LIKE ?)"
            params.extend([pattern, pattern])
        sql += " ORDER BY last_ts DESC, message_count DESC LIMIT ?"
        params.append(limit)
        async with self._lock:
            rows = await (await self.connection.execute(sql, params)).fetchall()
        refs = {
            str(row["sender_id"] or ""): SenderRef(
                platform=str(row["platform"] or ""),
                sender_id=str(row["sender_id"] or ""),
                display_name=str(row["display_name"] or ""),
                message_count=int(row["message_count"] or 0),
                first_ts=float(row["first_ts"] or 0.0),
                last_ts=float(row["last_ts"] or 0.0),
                is_bot=bool(row["is_bot"]),
            )
            for row in rows
        }
        if refs:
            placeholders = ",".join("?" for _ in refs)
            for row in await (
                await self.connection.execute(
                    "SELECT sender_id, sender_name FROM archive_sender_names "
                    f"WHERE sender_id IN ({placeholders}) ORDER BY last_ts DESC",
                    list(refs),
                )
            ).fetchall():
                ref = refs.get(str(row["sender_id"] or ""))
                name = str(row["sender_name"] or "")
                if ref is not None and name and name not in ref.names:
                    ref.names.append(name)
        return [ref.to_dict() for ref in refs.values()]

    async def sender_history(
        self,
        text: str,
        *,
        platform: str = "",
    ) -> dict[str, Any]:
        """Return identity + nickname timeline for one id or nickname."""
        resolution = await self.resolve_sender(text, platform=platform)
        result = resolution.to_dict()
        if not resolution.ids:
            return result
        placeholders = ",".join("?" for _ in resolution.ids)
        rows = await (
            await self.connection.execute(
                "SELECT platform, sender_id, sender_name, first_ts, last_ts, message_count "
                f"FROM archive_sender_names WHERE sender_id IN ({placeholders}) "
                "ORDER BY last_ts ASC",
                list(resolution.ids),
            )
        ).fetchall()
        result["history"] = [
            {
                "sender_id": str(row["sender_id"] or ""),
                "sender_name": str(row["sender_name"] or ""),
                "first_ts": float(row["first_ts"] or 0.0),
                "last_ts": float(row["last_ts"] or 0.0),
                "message_count": int(row["message_count"] or 0),
            }
            for row in rows
        ]
        return result

    @staticmethod
    async def _upsert_session(conn: aiosqlite.Connection, row: dict[str, Any]) -> None:
        await conn.execute(
            """
            INSERT INTO archive_sessions
                (session_id, session_type, group_id, first_ts, last_ts, message_count)
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(session_id) DO UPDATE SET
                session_type = excluded.session_type,
                group_id = excluded.group_id,
                last_ts = excluded.last_ts,
                message_count = archive_sessions.message_count + 1
            """,
            (
                row.get("session_id", ""),
                row.get("session_type", ""),
                row.get("group_id", ""),
                float(row.get("timestamp", time.time())),
                float(row.get("timestamp", time.time())),
            ),
        )

    async def build_windows(
        self,
        session_ids: Iterable[str],
        *,
        window_size: int,
        overlap: int,
        max_chars: int,
        partial: bool = False,
    ) -> list[int]:
        """Create windows for messages newer than each session's last window."""
        window_size = max(1, int(window_size))
        overlap = max(0, min(int(overlap), window_size - 1))
        created: list[int] = []
        async with self._lock:
            conn = self.connection
            for session_id in session_ids:
                try:
                    row = await (
                        await conn.execute(
                            "SELECT MAX(end_msg_id) AS last_end FROM archive_windows WHERE session_id = ?",
                            (session_id,),
                        )
                    ).fetchone()
                    last_end = int(row["last_end"]) if row and row["last_end"] is not None else 0
                    start_id = max(1, last_end - overlap + 1) if last_end else 1
                    rows = await (
                        await conn.execute(
                            """
                            SELECT id, sender_name, sender_id, content, timestamp
                            FROM archive_messages
                            WHERE session_id = ? AND id >= ?
                            ORDER BY id
                            """,
                            (session_id, start_id),
                        )
                    ).fetchall()
                    if not rows:
                        continue
                    # Do not create a duplicate window when there are no new messages.
                    if last_end and int(rows[-1]["id"]) <= last_end:
                        continue
                    while rows:
                        if len(rows) < window_size and not partial:
                            break
                        chunk = rows[:window_size]
                        if len(chunk) < (1 if window_size == 1 else 2):
                            break
                        text = self._window_text(chunk, max_chars)
                        cursor = await conn.execute(
                            """
                            INSERT OR IGNORE INTO archive_windows (
                                session_id, start_msg_id, end_msg_id,
                                start_ts, end_ts, window_text, status, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                            """,
                            (
                                session_id,
                                int(chunk[0]["id"]),
                                int(chunk[-1]["id"]),
                                float(chunk[0]["timestamp"]),
                                float(chunk[-1]["timestamp"]),
                                text,
                                time.time(),
                                time.time(),
                            ),
                        )
                        if cursor.rowcount > 0:
                            created.append(int(cursor.lastrowid))
                        if len(rows) <= window_size:
                            break
                        rows = rows[window_size - overlap :]
                except Exception:
                    continue
            await conn.commit()
        return created

    @staticmethod
    def _window_text(rows: list[aiosqlite.Row], max_chars: int) -> str:
        parts: list[str] = []
        for row in rows:
            sender = row["sender_name"] or row["sender_id"] or "未知"
            parts.append(f"{sender}: {row['content']}")
        text = "\n".join(parts)
        if max_chars > 0 and len(text) > max_chars:
            text = text[: max_chars - 1] + "…"
        return text

    async def flush_partial_windows(
        self,
        *,
        idle_seconds: int,
        window_size: int,
        overlap: int,
        max_chars: int,
    ) -> list[int]:
        cutoff = time.time() - max(0, int(idle_seconds))
        async with self._lock:
            rows = await (
                await self.connection.execute(
                    """
                    SELECT m.session_id AS session_id
                    FROM archive_messages m
                    WHERE m.timestamp <= ?
                      AND m.id > COALESCE(
                          (SELECT MAX(w.end_msg_id) FROM archive_windows w
                           WHERE w.session_id = m.session_id), 0)
                    GROUP BY m.session_id
                    """,
                    (cutoff,),
                )
            ).fetchall()
            sessions = [row["session_id"] for row in rows]
        if not sessions:
            return []
        return await self.build_windows(
            sessions,
            window_size=window_size,
            overlap=overlap,
            max_chars=max_chars,
            partial=True,
        )

    async def pending_windows(self, limit: int = 16) -> list[aiosqlite.Row]:
        async with self._lock:
            rows = await (
                await self.connection.execute(
                    """
                    SELECT id, window_text
                    FROM archive_windows
                    WHERE status IN ('pending', 'error') AND attempts < 5
                    ORDER BY id
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                )
            ).fetchall()
            return list(rows)

    async def pending_window_count(self) -> int:
        async with self._lock:
            row = await (
                await self.connection.execute(
                    "SELECT COUNT(*) AS n FROM archive_windows WHERE status != 'done'"
                )
            ).fetchone()
            return int(row["n"]) if row else 0

    async def set_window_embedding(
        self,
        window_id: int,
        *,
        embedding: bytes,
        model: str,
        dim: int,
    ) -> None:
        async with self._lock:
            await self.connection.execute(
                """
                UPDATE archive_windows
                SET embedding = ?, embed_model = ?, embed_dim = ?,
                    status = 'done', error = '', updated_at = ?
                WHERE id = ?
                """,
                (embedding, model, dim, time.time(), int(window_id)),
            )
            await self.connection.commit()

    async def mark_window_error(self, window_id: int, error: str) -> None:
        async with self._lock:
            await self.connection.execute(
                """
                UPDATE archive_windows
                SET status = 'error', error = ?, attempts = attempts + 1,
                    updated_at = ?
                WHERE id = ?
                """,
                (str(error)[:500], time.time(), int(window_id)),
            )
            await self.connection.commit()

    async def load_vectors(self) -> list[tuple[int, bytes, int]]:
        async with self._lock:
            rows = await (
                await self.connection.execute(
                    "SELECT id, embedding, embed_dim FROM archive_windows WHERE status = 'done' AND embedding IS NOT NULL"
                )
            ).fetchall()
            return [
                (int(row["id"]), bytes(row["embedding"]), int(row["embed_dim"] or 0))
                for row in rows
            ]

    async def search_fts(
        self,
        match: str,
        limit: int,
        session_ids: Iterable[str] | None = None,
        *,
        exclude_sessions: Iterable[str] | None = None,
        exclude_groups: Iterable[str] | None = None,
    ) -> list[aiosqlite.Row]:
        if not match:
            return []
        sessions = [str(item) for item in (session_ids or [])]
        if session_ids is not None and not sessions:
            return []
        excluded_sessions = [str(item) for item in (exclude_sessions or [])]
        excluded_groups = [str(item) for item in (exclude_groups or [])]
        async with self._lock:
            try:
                sql = """
                    SELECT m.*, bm25(archive_fts) AS fts_rank
                    FROM archive_fts
                    JOIN archive_messages m ON m.id = archive_fts.rowid
                    WHERE archive_fts MATCH ?
                """
                params: list[Any] = [match]
                if sessions:
                    placeholders = ",".join("?" for _ in sessions)
                    sql += f" AND m.session_id IN ({placeholders})"
                    params.extend(sessions)
                if excluded_sessions:
                    placeholders = ",".join("?" for _ in excluded_sessions)
                    sql += f" AND m.session_id NOT IN ({placeholders})"
                    params.extend(excluded_sessions)
                if excluded_groups:
                    placeholders = ",".join("?" for _ in excluded_groups)
                    sql += f" AND m.group_id NOT IN ({placeholders})"
                    params.extend(excluded_groups)
                sql += " ORDER BY fts_rank LIMIT ?"
                params.append(max(1, int(limit)))
                rows = await (await self.connection.execute(sql, params)).fetchall()
            except Exception:
                return []
            return list(rows)

    async def search_exact(
        self,
        query: str,
        limit: int,
        session_ids: Iterable[str] | None = None,
        *,
        exclude_sessions: Iterable[str] | None = None,
        exclude_groups: Iterable[str] | None = None,
    ) -> list[aiosqlite.Row]:
        from .text import escape_like

        pattern = f"%{escape_like(query)}%"
        sessions = [str(item) for item in (session_ids or [])]
        if session_ids is not None and not sessions:
            return []
        excluded_sessions = [str(item) for item in (exclude_sessions or [])]
        excluded_groups = [str(item) for item in (exclude_groups or [])]
        async with self._lock:
            sql = """
                SELECT * FROM archive_messages
                WHERE (content LIKE ? ESCAPE '\\'
                   OR sender_name LIKE ? ESCAPE '\\'
                   OR sender_id = ?)
            """
            params: list[Any] = [pattern, pattern, query]
            if sessions:
                placeholders = ",".join("?" for _ in sessions)
                sql += f" AND session_id IN ({placeholders})"
                params.extend(sessions)
            if excluded_sessions:
                placeholders = ",".join("?" for _ in excluded_sessions)
                sql += f" AND session_id NOT IN ({placeholders})"
                params.extend(excluded_sessions)
            if excluded_groups:
                placeholders = ",".join("?" for _ in excluded_groups)
                sql += f" AND group_id NOT IN ({placeholders})"
                params.extend(excluded_groups)
            sql += " ORDER BY id DESC LIMIT ?"
            params.append(max(1, int(limit)))
            rows = await (await self.connection.execute(sql, params)).fetchall()
            return list(rows)

    async def get_messages(self, ids: Iterable[int]) -> list[aiosqlite.Row]:
        ids = list(dict.fromkeys(int(item) for item in ids))
        if not ids:
            return []
        # SQLite MAX_VARIABLE_NUMBER 上限为 32766；向量缓存全量刷新时会一次传入
        # 全部消息 ID（超过 3.2 万即触发 too many SQL variables）。分批查询后
        # 仍按原 id 升序返回，保持语义不变。
        rows_by_id: dict[int, aiosqlite.Row] = {}
        async with self._lock:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = await (
                    await self.connection.execute(
                        f"SELECT * FROM archive_messages WHERE id IN ({placeholders})",
                        chunk,
                    )
                ).fetchall()
                for row in rows:
                    rows_by_id[int(row["id"])] = row
        return [rows_by_id[k] for k in sorted(rows_by_id)]

    async def get_context(
        self, session_id: str, message_id: int, before: int, after: int
    ) -> list[aiosqlite.Row]:
        async with self._lock:
            center = await (
                await self.connection.execute(
                    "SELECT id FROM archive_messages WHERE id = ? AND session_id = ?",
                    (int(message_id), session_id),
                )
            ).fetchone()
            if center is None:
                return []
            lower = int(center["id"]) - max(0, int(before))
            upper = int(center["id"]) + max(0, int(after))
            rows = await (
                await self.connection.execute(
                    """
                    SELECT * FROM archive_messages
                    WHERE session_id = ? AND id BETWEEN ? AND ?
                    ORDER BY id
                    """,
                    (session_id, lower, upper),
                )
            ).fetchall()
            return list(rows)

    async def get_windows(self, ids: Iterable[int]) -> list[aiosqlite.Row]:
        ids = list(dict.fromkeys(int(item) for item in ids))
        if not ids:
            return []
        rows_by_id: dict[int, aiosqlite.Row] = {}
        async with self._lock:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = await (
                    await self.connection.execute(
                        f"SELECT * FROM archive_windows WHERE id IN ({placeholders})",
                        chunk,
                    )
                ).fetchall()
                for row in rows:
                    rows_by_id[int(row["id"])] = row
        return [rows_by_id[k] for k in sorted(rows_by_id)]

    async def messages_in_range(
        self, session_id: str, start_id: int, end_id: int
    ) -> list[aiosqlite.Row]:
        async with self._lock:
            rows = await (
                await self.connection.execute(
                    """
                    SELECT * FROM archive_messages
                    WHERE session_id = ? AND id BETWEEN ? AND ?
                    ORDER BY id
                    """,
                    (session_id, int(start_id), int(end_id)),
                )
            ).fetchall()
            return list(rows)

    async def windows_for_message_ids(self, ids: Iterable[int]) -> list[aiosqlite.Row]:
        ids = [int(item) for item in ids]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        async with self._lock:
            rows = await (
                await self.connection.execute(
                    f"""
                    SELECT * FROM archive_windows
                    WHERE start_msg_id IN ({placeholders})
                       OR end_msg_id IN ({placeholders})
                    ORDER BY id
                    """,
                    ids + ids,
                )
            ).fetchall()
            return list(rows)

    async def allowed_session_ids(
        self, identity: str, platform: str, *, ignore_platform: bool
    ) -> list[str]:
        if not identity:
            return []
        async with self._lock:
            if ignore_platform:
                rows = await (
                    await self.connection.execute(
                        "SELECT DISTINCT session_id FROM archive_participants WHERE identity = ?",
                        (identity,),
                    )
                ).fetchall()
            else:
                rows = await (
                    await self.connection.execute(
                        "SELECT DISTINCT session_id FROM archive_participants WHERE identity = ? AND platform = ?",
                        (identity, platform),
                    )
                ).fetchall()
            return [str(row["session_id"]) for row in rows]

    async def list_audit(
        self,
        limit: int = 50,
        offset: int = 0,
        *,
        viewer: str = "",
        session: str = "",
        error_only: bool = False,
    ) -> tuple[list[aiosqlite.Row], int]:
        limit = max(1, min(500, int(limit)))
        offset = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        if viewer:
            clauses.append("viewer_identity LIKE ?")
            params.append(f"%{viewer}%")
        if session:
            clauses.append("current_session LIKE ?")
            params.append(f"%{session}%")
        if error_only:
            clauses.append("error != ''")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        async with self._lock:
            total_row = await (await self.connection.execute(
                f"SELECT COUNT(*) AS n FROM archive_tool_audit{where}", params
            )).fetchone()
            rows = await (await self.connection.execute(
                f"SELECT * FROM archive_tool_audit{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                params + [limit, offset],
            )).fetchall()
            return list(rows), int(total_row["n"]) if total_row else 0

    async def prune_audit(self, cutoff: float) -> int:
        async with self._lock:
            cursor = await self.connection.execute(
                "DELETE FROM archive_tool_audit WHERE ts < ?", (float(cutoff),)
            )
            await self.connection.commit()
            return int(cursor.rowcount or 0)

    async def audit_count(self) -> int:
        row = await (await self.connection.execute(
            "SELECT COUNT(*) AS n FROM archive_tool_audit"
        )).fetchone()
        return int(row["n"]) if row else 0

    async def session_message_counts(self) -> list[dict[str, Any]]:
        """Return per-session message counts for blacklist diagnostics."""
        async with self._lock:
            rows = await (
                await self.connection.execute(
                    """
                    SELECT session_id, group_id, COUNT(*) AS n
                    FROM archive_messages
                    GROUP BY session_id, group_id
                    ORDER BY n DESC
                    """
                )
            ).fetchall()
            return [
                {
                    "session_id": str(row["session_id"]),
                    "group_id": str(row["group_id"] or ""),
                    "count": int(row["n"]),
                }
                for row in rows
            ]

    async def session_meta(self) -> dict[str, Any]:
        async with self._lock:
            message_row = await (
                await self.connection.execute(
                    "SELECT COUNT(*) AS n FROM archive_messages"
                )
            ).fetchone()
            session_row = await (
                await self.connection.execute(
                    "SELECT COUNT(*) AS n FROM archive_sessions"
                )
            ).fetchone()
            window_row = await (
                await self.connection.execute(
                    """
                    SELECT COUNT(*) AS total,
                           SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done,
                           SUM(CASE WHEN status != 'done' THEN 1 ELSE 0 END) AS pending
                    FROM archive_windows
                    """
                )
            ).fetchone()
            return {
                "messages": int(message_row["n"]) if message_row else 0,
                "sessions": int(session_row["n"]) if session_row else 0,
                "windows": int(window_row["total"] or 0) if window_row else 0,
                "windows_done": int(window_row["done"] or 0) if window_row else 0,
                "windows_pending": int(window_row["pending"] or 0) if window_row else 0,
                "db_bytes": self.db_path.stat().st_size if self.db_path.exists() else 0,
            }

    async def rebuild_windows(
        self,
        session_ids: Iterable[str],
        *,
        window_size: int,
        overlap: int,
        max_chars: int,
    ) -> list[int]:
        sessions = [str(item) for item in session_ids if str(item)]
        if not sessions:
            return []
        async with self._lock:
            placeholders = ",".join("?" for _ in sessions)
            await self.connection.execute(
                f"DELETE FROM archive_windows WHERE session_id IN ({placeholders})",
                sessions,
            )
            await self.connection.commit()
        return await self.build_windows(
            sessions,
            window_size=window_size,
            overlap=overlap,
            max_chars=max_chars,
            partial=True,
        )

    async def compact(self) -> dict[str, Any]:
        """Checkpoint WAL and VACUUM the archive database."""
        before = self.db_path.stat().st_size if self.db_path.exists() else 0
        async with self._lock:
            await self.connection.commit()
            cursor = await self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            await cursor.fetchall()
            await cursor.close()

            def _vacuum() -> None:
                conn = sqlite3.connect(str(self.db_path), timeout=30)
                try:
                    conn.execute("PRAGMA busy_timeout=30000")
                    conn.execute("VACUUM")
                finally:
                    conn.close()

            await asyncio.to_thread(_vacuum)
            cursor = await self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            await cursor.fetchall()
            await cursor.close()
        after = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {"ok": True, "before_bytes": before, "after_bytes": after}

    async def verify_integrity(self) -> dict[str, Any]:
        async with self._lock:
            conn = self.connection
            integrity = await (await conn.execute("PRAGMA integrity_check")).fetchone()
            integrity_text = str(integrity[0]) if integrity else "unknown"
            messages = int(
                (await (await conn.execute("SELECT COUNT(*) FROM archive_messages")).fetchone())[0]
            )
            windows = int(
                (await (await conn.execute("SELECT COUNT(*) FROM archive_windows")).fetchone())[0]
            )
            fts = int(
                (await (await conn.execute("SELECT COUNT(*) FROM archive_fts")).fetchone())[0]
            )
            sessions = int(
                (await (await conn.execute("SELECT COUNT(*) FROM archive_sessions")).fetchone())[0]
            )
            version = int((await (await conn.execute("PRAGMA user_version")).fetchone())[0])
        return {
            "ok": integrity_text.lower() == "ok" and fts == messages,
            "integrity": integrity_text,
            "schema_version": version,
            "messages": messages,
            "windows": windows,
            "fts": fts,
            "sessions": sessions,
            "fts_matches_messages": fts == messages,
        }

    async def restore_from_backup(self, backup_path: str | Path) -> dict[str, Any]:
        backup = Path(backup_path)
        if not backup.exists():
            raise FileNotFoundError(str(backup))
        check = sqlite3.connect(f"file:{backup}?mode=ro", uri=True)
        try:
            integrity = check.execute("PRAGMA integrity_check").fetchone()
            if not integrity or str(integrity[0]).lower() != "ok":
                raise ValueError(f"backup integrity_check failed: {integrity}")
            tables = {
                str(row[0])
                for row in check.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "archive_messages" not in tables:
                raise ValueError("backup is not a LivingArchive database")
        finally:
            check.close()
        async with self._lock:
            await self.connection.commit()
            cursor = await self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            await cursor.fetchall()
            await cursor.close()
            source = await aiosqlite.connect(str(backup))
            try:
                await source.backup(self.connection)
            finally:
                await source.close()
            await self._apply_migrations(self.connection)
            cursor = await self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            await cursor.fetchall()
            await cursor.close()
            await self.connection.commit()
        return await self.verify_integrity()

    async def delete_message_ids(self, ids: Iterable[int]) -> dict[str, Any]:
        """Delete specific messages, their FTS rows and affected session windows."""
        values = [int(item) for item in ids]
        if not values:
            return {"deleted": 0, "sessions": []}
        async with self._lock:
            conn = self.connection
            sessions = sorted(
                {
                    str(row["session_id"])
                    for row in await (
                        await conn.execute(
                            "SELECT DISTINCT session_id FROM archive_messages WHERE id IN (%s)"
                            % ",".join("?" for _ in values),
                            values,
                        )
                    ).fetchall()
                }
            )
            for start in range(0, len(values), 500):
                chunk = values[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                await conn.execute(
                    f"DELETE FROM archive_fts WHERE rowid IN ({placeholders})", chunk
                )
                await conn.execute(
                    f"DELETE FROM archive_messages WHERE id IN ({placeholders})", chunk
                )
            if sessions:
                placeholders = ",".join("?" for _ in sessions)
                await conn.execute(
                    f"DELETE FROM archive_windows WHERE session_id IN ({placeholders})",
                    sessions,
                )
            await conn.execute(
                """
                UPDATE archive_sessions
                SET message_count = (
                    SELECT COUNT(*) FROM archive_messages m
                    WHERE m.session_id = archive_sessions.session_id
                )
                """
            )
            await conn.execute(
                "DELETE FROM archive_participants WHERE session_id IN "
                "(SELECT session_id FROM archive_sessions WHERE message_count = 0)"
            )
            await conn.execute("DELETE FROM archive_sessions WHERE message_count = 0")
            await self._rebuild_sender_registry(conn)
            await conn.commit()
            return {"deleted": len(values), "sessions": sessions}

    async def oldest_message_ids(self, limit: int) -> list[int]:
        limit = max(1, int(limit))
        rows = await (
            await self.connection.execute(
                "SELECT id FROM archive_messages ORDER BY timestamp, id LIMIT ?",
                (limit,),
            )
        ).fetchall()
        return [int(row["id"]) for row in rows]

    async def reset_embeddings(self) -> None:
        async with self._lock:
            await self.connection.execute(
                "UPDATE archive_windows SET status = 'pending', embedding = NULL, attempts = 0, error = ''"
            )
            await self.connection.commit()

    async def range_messages(
        self,
        *,
        session_id: str,
        start_ts: float | None = None,
        end_ts: float | None = None,
        sender: str = "",
    ) -> list[aiosqlite.Row]:
        """Return all messages in a session/time range in chronological order."""
        where = ["session_id = ?"]
        params: list[Any] = [session_id]
        if start_ts is not None:
            where.append("timestamp >= ?")
            params.append(float(start_ts))
        if end_ts is not None:
            where.append("timestamp <= ?")
            params.append(float(end_ts))
        if sender:
            resolution = await self.resolve_sender(sender)
            clause, sender_params = self.sender_sql_clause(resolution)
            if clause:
                where.append(clause)
                params.extend(sender_params)
            else:
                where.append(
                    "(sender_name LIKE ? OR sender_id = ? OR sender_identity LIKE ?)"
                )
                pattern = f"%{sender}%"
                params.extend([pattern, sender, pattern])
        sql = (
            "SELECT * FROM archive_messages WHERE "
            + " AND ".join(where)
            + " ORDER BY timestamp ASC, id ASC"
        )
        async with self._lock:
            rows = await (await self.connection.execute(sql, params)).fetchall()
        return list(rows)

    async def query_messages(
        self,
        *,
        session_id: str = "",
        sender: str = "",
        query: str = "",
        start_ts: float | None = None,
        end_ts: float | None = None,
        limit: int = 50,
        offset: int = 0,
        exclude_session_ids: Iterable[str] | None = None,
        exclude_group_ids: Iterable[str] | None = None,
    ) -> tuple[list[aiosqlite.Row], int]:
        """Paginated raw-message query used by the dashboard."""
        limit = max(1, min(500, int(limit)))
        offset = max(0, int(offset))
        where: list[str] = []
        params: list[Any] = []
        from_clause = "FROM archive_messages m"
        if query:
            match = fts_match_query(query)
            if match:
                from_clause = (
                    "FROM archive_fts JOIN archive_messages m ON m.id = archive_fts.rowid"
                )
                where.append("archive_fts MATCH ?")
                params.append(match)
        if session_id:
            where.append("m.session_id = ?")
            params.append(session_id)
        if sender:
            resolution = await self.resolve_sender(sender)
            clause, sender_params = self.sender_sql_clause(resolution, prefix="m.")
            if clause:
                where.append(clause)
                params.extend(sender_params)
            else:
                where.append(
                    "(m.sender_name LIKE ? OR m.sender_id = ? OR m.sender_identity LIKE ?)"
                )
                pattern = f"%{sender}%"
                params.extend([pattern, sender, pattern])
        if start_ts is not None:
            where.append("m.timestamp >= ?")
            params.append(float(start_ts))
        if end_ts is not None:
            where.append("m.timestamp <= ?")
            params.append(float(end_ts))
        excluded_sessions = [str(item) for item in (exclude_session_ids or [])]
        if excluded_sessions:
            placeholders = ",".join("?" for _ in excluded_sessions)
            where.append(f"m.session_id NOT IN ({placeholders})")
            params.extend(excluded_sessions)
        excluded_groups = [str(item) for item in (exclude_group_ids or [])]
        if excluded_groups:
            placeholders = ",".join("?" for _ in excluded_groups)
            where.append(f"m.group_id NOT IN ({placeholders})")
            params.extend(excluded_groups)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        async with self._lock:
            count_sql = f"SELECT COUNT(*) AS n {from_clause}{where_sql}"
            count_row = await (await self.connection.execute(count_sql, params)).fetchone()
            total = int(count_row["n"]) if count_row else 0
            sql = f"SELECT m.* {from_clause}{where_sql}"
            if query:
                sql += " ORDER BY m.timestamp DESC, m.id DESC"
            else:
                sql += " ORDER BY m.timestamp DESC, m.id DESC"
            sql += " LIMIT ? OFFSET ?"
            rows = await (
                await self.connection.execute(sql, params + [limit, offset])
            ).fetchall()
            return list(rows), total

    async def get_meta(self, key: str, default: str = "") -> str:
        async with self._lock:
            row = await (
                await self.connection.execute(
                    "SELECT value FROM archive_meta WHERE key = ?", (key,)
                )
            ).fetchone()
            return str(row["value"]) if row else default

    async def set_meta(self, key: str, value: str) -> None:
        async with self._lock:
            await self.connection.execute(
                "INSERT INTO archive_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            await self.connection.commit()

    async def record_import_batch(
        self,
        *,
        session_id: str,
        source_path: str,
        scanned: int,
        imported: int,
        skipped: int,
    ) -> None:
        async with self._lock:
            await self.connection.execute(
                """
                INSERT INTO archive_import_batches
                    (imported_at, session_id, source_path, scanned, imported, skipped)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (time.time(), session_id, source_path, scanned, imported, skipped),
            )
            await self.connection.commit()

    async def list_import_batches(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(500, int(limit)))
        rows = await (
            await self.connection.execute(
                "SELECT * FROM archive_import_batches ORDER BY id DESC LIMIT ?",
                (limit,),
            )
        ).fetchall()
        return [dict(row) for row in rows]

    async def delete_imported_journal(self, session_id: str) -> dict[str, Any]:
        """Delete rows inserted by the legacy journal importer for one session.

        Imported rows are identifiable by empty message_id and empty raw_json;
        live captures always carry at least one of them. Windows for the session
        are dropped and must be rebuilt by the caller.
        """
        async with self._lock:
            conn = self.connection
            rows = await (
                await conn.execute(
                    """
                    SELECT id FROM archive_messages
                    WHERE session_id = ?
                      AND (origin = 'journal'
                           OR (message_id = '' AND raw_json IS NULL))
                    """,
                    (session_id,),
                )
            ).fetchall()
            ids = [int(row["id"]) for row in rows]
            if not ids:
                return {"deleted": 0, "session_id": session_id}
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                await conn.execute(
                    f"DELETE FROM archive_fts WHERE rowid IN ({placeholders})", chunk
                )
            await conn.execute(
                """
                DELETE FROM archive_messages
                WHERE session_id = ?
                  AND (origin = 'journal'
                       OR (message_id = '' AND raw_json IS NULL))
                """,
                (session_id,),
            )
            await conn.execute(
                "DELETE FROM archive_windows WHERE session_id = ?", (session_id,)
            )
            await conn.execute(
                """
                UPDATE archive_sessions
                SET message_count = (
                    SELECT COUNT(*) FROM archive_messages m
                    WHERE m.session_id = archive_sessions.session_id
                )
                """
            )
            await conn.execute(
                "DELETE FROM archive_participants WHERE session_id IN "
                "(SELECT session_id FROM archive_sessions WHERE message_count = 0)"
            )
            await conn.execute("DELETE FROM archive_sessions WHERE message_count = 0")
            await conn.commit()
            return {"deleted": len(ids), "session_id": session_id}

    async def delete_older_than(self, cutoff: float) -> dict[str, Any]:
        """Delete raw messages older than cutoff and invalidate affected windows.

        The caller rebuilds windows for the returned session ids after this
        method returns (window rebuilding is intentionally outside the write
        lock).
        """
        async with self._lock:
            conn = self.connection
            rows = await (
                await conn.execute(
                    "SELECT id, session_id FROM archive_messages WHERE timestamp < ?",
                    (float(cutoff),),
                )
            ).fetchall()
            if not rows:
                return {"deleted": 0, "sessions": []}
            ids = [int(row["id"]) for row in rows]
            sessions = sorted({str(row["session_id"]) for row in rows})
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                await conn.execute(
                    f"DELETE FROM archive_fts WHERE rowid IN ({placeholders})", chunk
                )
            await conn.execute(
                "DELETE FROM archive_messages WHERE timestamp < ?", (float(cutoff),)
            )
            if sessions:
                placeholders = ",".join("?" for _ in sessions)
                await conn.execute(
                    f"DELETE FROM archive_windows WHERE session_id IN ({placeholders})",
                    sessions,
                )
            await conn.execute(
                """
                UPDATE archive_sessions
                SET message_count = (
                    SELECT COUNT(*) FROM archive_messages m
                    WHERE m.session_id = archive_sessions.session_id
                )
                """
            )
            await conn.execute(
                "DELETE FROM archive_participants WHERE session_id IN "
                "(SELECT session_id FROM archive_sessions WHERE message_count = 0)"
            )
            await conn.execute(
                "DELETE FROM archive_sessions WHERE message_count = 0"
            )
            await self._rebuild_sender_registry(conn)
            await conn.commit()
            return {"deleted": len(ids), "sessions": sessions}

    async def audit(
        self,
        *,
        viewer_identity: str,
        current_session: str,
        scope_mode: str,
        cross_session: bool,
        query_hash: str,
        query_text: str = "",
        result_count: int = 0,
        latency_ms: float = 0.0,
        error: str = "",
    ) -> None:
        async with self._lock:
            await self.connection.execute(
                """
                INSERT INTO archive_tool_audit (
                    ts, viewer_identity, current_session, scope_mode,
                    cross_session, query_hash, query_text, result_count,
                    latency_ms, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(),
                    viewer_identity,
                    current_session,
                    scope_mode,
                    1 if cross_session else 0,
                    query_hash,
                    query_text,
                    int(result_count),
                    float(latency_ms),
                    str(error)[:500],
                ),
            )
            await self.connection.commit()
