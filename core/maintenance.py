"""Backup and retention maintenance for LivingArchive."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .config import cfg


def _backup_sync(src: str, dst: str) -> None:
    source = sqlite3.connect(src)
    try:
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


class MaintenanceService:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self.data_dir = Path(plugin.data_dir)
        self.backup_dir = self.data_dir / "backups"
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self._last_backup_at = 0.0
        self._last_prune_at = 0.0
        self._last_audit_prune_at = 0.0
        self._last_compact_at = 0.0
        self._last_limits_at = 0.0
        self._last_media_prune_at = 0.0

    @property
    def enabled(self) -> bool:
        return bool(cfg(self.plugin.config, "storage.backup_enabled", True))

    @property
    def backup_keep_days(self) -> int:
        try:
            return max(1, int(cfg(self.plugin.config, "storage.backup_keep_days", 7)))
        except (TypeError, ValueError):
            return 7

    @property
    def retention_days(self) -> int:
        try:
            return max(0, int(cfg(self.plugin.config, "storage.retention_days", 0)))
        except (TypeError, ValueError):
            return 0

    @property
    def audit_keep_days(self) -> int:
        try:
            return max(0, int(cfg(self.plugin.config, "storage.audit_keep_days", 30)))
        except (TypeError, ValueError):
            return 30

    @property
    def media_keep_days(self) -> int:
        try:
            return max(0, int(cfg(self.plugin.config, "capture.media_keep_days", 30)))
        except (TypeError, ValueError):
            return 30

    @property
    def max_messages(self) -> int:
        try:
            return max(0, int(cfg(self.plugin.config, "storage.max_messages", 0)))
        except (TypeError, ValueError):
            return 0

    @property
    def max_db_mb(self) -> int:
        try:
            return max(0, int(cfg(self.plugin.config, "storage.max_db_mb", 0)))
        except (TypeError, ValueError):
            return 0

    @property
    def auto_compact(self) -> bool:
        return bool(cfg(self.plugin.config, "storage.auto_compact", True))

    @property
    def maintenance_hour(self) -> int:
        try:
            hour = int(cfg(self.plugin.config, "storage.maintenance_hour", 4))
        except (TypeError, ValueError):
            hour = 4
        return hour if 0 <= hour <= 23 else -1

    def _within_window(self) -> bool:
        hour = self.maintenance_hour
        if hour < 0:
            return True
        return datetime.now().hour == hour

    async def start(self) -> None:
        self._last_backup_at = float(await self.plugin.store.get_meta("last_backup_at", "0") or 0)
        self._last_prune_at = float(await self.plugin.store.get_meta("last_prune_at", "0") or 0)
        self._last_audit_prune_at = float(
            await self.plugin.store.get_meta("last_audit_prune_at", "0") or 0
        )
        self._last_compact_at = float(
            await self.plugin.store.get_meta("last_compact_at", "0") or 0
        )
        self._last_limits_at = float(
            await self.plugin.store.get_meta("last_limits_at", "0") or 0
        )
        self._last_media_prune_at = float(
            await self.plugin.store.get_meta("last_media_prune_at", "0") or 0
        )
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._task = None

    async def _loop(self) -> None:
        # Give startup capture a moment, then run due maintenance once.
        await asyncio.sleep(10)
        while not self._stop.is_set():
            try:
                await self.run_due()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[LivingArchive] maintenance failed: {exc}")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=3600)
            except asyncio.TimeoutError:
                pass

    async def _rebuild_sessions(self, sessions: list[str]) -> int:
        if not sessions:
            return 0
        window_size, overlap = self.plugin._window_settings()
        try:
            created = await self.plugin.store.build_windows(
                sessions,
                window_size=window_size,
                overlap=overlap,
                max_chars=max(200, int(cfg(self.plugin.config, "embedding.max_chars", 2000))),
                partial=True,
            )
        except Exception as exc:
            logger.warning(f"[LivingArchive] rebuild after delete failed: {exc}")
            return 0
        if created:
            self.plugin.embedding.kick()
            self.plugin.search.invalidate_vectors()
        return len(created)

    async def enforce_limits(self) -> dict[str, Any]:
        """Enforce max_messages and max_db_mb, oldest rows first."""
        deleted = 0
        sessions: set[str] = set()
        max_messages = self.max_messages
        if max_messages > 0:
            meta = await self.plugin.store.session_meta()
            total = int(meta.get("messages", 0))
            overflow = total - max_messages
            if overflow > 0:
                ids = await self.plugin.store.oldest_message_ids(overflow)
                result = await self.plugin.store.delete_message_ids(ids)
                deleted += int(result.get("deleted", 0))
                sessions.update(result.get("sessions", []))
        max_db_mb = self.max_db_mb
        if max_db_mb > 0:
            limit = max_db_mb * 1024 * 1024
            for _ in range(8):
                size = self.plugin.db_path.stat().st_size if self.plugin.db_path.exists() else 0
                if size <= limit:
                    break
                meta = await self.plugin.store.session_meta()
                total = int(meta.get("messages", 0))
                if total <= 0:
                    break
                batch = max(10, min(total, max(10, total // 10)))
                ids = await self.plugin.store.oldest_message_ids(batch)
                result = await self.plugin.store.delete_message_ids(ids)
                deleted += int(result.get("deleted", 0))
                sessions.update(result.get("sessions", []))
                await self.plugin.store.compact()
        created = await self._rebuild_sessions(sorted(sessions))
        if deleted:
            logger.info(
                f"[LivingArchive] limits enforced: deleted {deleted} messages, rebuilt {created} windows"
            )
        return {"deleted": deleted, "sessions": sorted(sessions), "windows": created}

    async def run_due(self) -> None:
        now = time.time()
        within_window = self._within_window()
        backup_overdue = now - self._last_backup_at >= 86400
        backup_catchup = self._last_backup_at == 0 or now - self._last_backup_at >= 26 * 3600
        if self.enabled and backup_overdue and (within_window or backup_catchup):
            await self.backup_now(trigger="scheduled")
        prune_overdue = now - self._last_prune_at >= 86400
        prune_catchup = self._last_prune_at == 0 or now - self._last_prune_at >= 26 * 3600
        if self.retention_days > 0 and prune_overdue and (within_window or prune_catchup):
            await self.prune_now(trigger="scheduled")
        audit_keep = self.audit_keep_days
        audit_overdue = now - self._last_audit_prune_at >= 86400
        audit_catchup = self._last_audit_prune_at == 0 or now - self._last_audit_prune_at >= 26 * 3600
        if audit_keep > 0 and audit_overdue and (within_window or audit_catchup):
            deleted = await self.plugin.store.prune_audit(now - audit_keep * 86400)
            self._last_audit_prune_at = now
            await self.plugin.store.set_meta("last_audit_prune_at", str(now))
            if deleted:
                logger.info(f"[LivingArchive] audit pruned: {deleted} rows older than {audit_keep} days")
        limits_due = now - self._last_limits_at >= 86400
        limits_catchup = self._last_limits_at == 0 or now - self._last_limits_at >= 26 * 3600
        if (self.max_messages > 0 or self.max_db_mb > 0) and limits_due and (
            within_window or limits_catchup
        ):
            await self.enforce_limits()
            self._last_limits_at = now
            await self.plugin.store.set_meta("last_limits_at", str(now))
        media_keep = self.media_keep_days
        media_overdue = now - self._last_media_prune_at >= 86400
        media_catchup = self._last_media_prune_at == 0 or now - self._last_media_prune_at >= 26 * 3600
        if media_keep > 0 and media_overdue and (within_window or media_catchup):
            await self.prune_media_now(trigger="scheduled")
        compact_due = now - self._last_compact_at >= 86400
        compact_catchup = self._last_compact_at > 0 and now - self._last_compact_at >= 26 * 3600
        if self.auto_compact and compact_due and (within_window or compact_catchup):
            try:
                await self.plugin.store.compact()
            except Exception as exc:
                logger.warning(f"[LivingArchive] auto compact failed: {exc}")
            self._last_compact_at = now
            await self.plugin.store.set_meta("last_compact_at", str(now))

    async def backup_now(self, *, trigger: str = "manual") -> dict[str, Any]:
        if not self.enabled and trigger == "scheduled":
            return {"ok": False, "reason": "backup disabled"}
        async with self._lock:
            return await self._create_backup_locked(trigger)

    async def _create_backup_locked(self, trigger: str) -> dict[str, Any]:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = self.backup_dir / f"archive_backup_{stamp}.db"
        counter = 1
        while target.exists():
            target = self.backup_dir / f"archive_backup_{stamp}_{counter}.db"
            counter += 1
        try:
            await asyncio.to_thread(_backup_sync, str(self.plugin.db_path), str(target))
        except Exception as exc:
            logger.error(f"[LivingArchive] backup failed: {exc}", exc_info=True)
            return {"ok": False, "error": str(exc)}
        self._last_backup_at = time.time()
        await self.plugin.store.set_meta("last_backup_at", str(self._last_backup_at))
        pruned = self._prune_backup_files()
        logger.info(
            f"[LivingArchive] backup done ({trigger}): {target.name} "
            f"(pruned {pruned} old backups)"
        )
        return {
            "ok": True,
            "path": str(target),
            "size_bytes": target.stat().st_size,
            "pruned": pruned,
            "trigger": trigger,
        }

    async def prune_now(
        self, *, days: int | None = None, trigger: str = "manual"
    ) -> dict[str, Any]:
        retention = self.retention_days if days is None else max(0, int(days))
        if retention <= 0:
            return {"ok": False, "reason": "retention disabled (retention_days=0)"}
        async with self._lock:
            if self.enabled and time.time() - self._last_backup_at >= 86400:
                pre_backup = await self._create_backup_locked("pre-prune")
                if not pre_backup.get("ok"):
                    return {"ok": False, "error": "pre-prune backup failed; retention aborted"}
            cutoff = time.time() - retention * 86400
            result = await self.plugin.store.delete_older_than(cutoff)
            sessions = result.get("sessions") or []
            if sessions:
                try:
                    await self.plugin.store.build_windows(
                        sessions,
                        window_size=max(2, int(cfg(self.plugin.config, "capture.window_size", 8))),
                        overlap=max(0, int(cfg(self.plugin.config, "capture.window_overlap", 2))),
                        max_chars=max(200, int(cfg(self.plugin.config, "embedding.max_chars", 2000))),
                        partial=True,
                    )
                    self.plugin.embedding.kick()
                    self.plugin.search.invalidate_vectors()
                except Exception as exc:
                    logger.warning(f"[LivingArchive] window rebuild after prune failed: {exc}")
            self._last_prune_at = time.time()
            await self.plugin.store.set_meta("last_prune_at", str(self._last_prune_at))
            logger.info(
                f"[LivingArchive] retention done ({trigger}): deleted {result.get('deleted', 0)} "
                f"messages older than {retention} days"
            )
            return {
                "ok": True,
                "deleted": int(result.get("deleted", 0)),
                "sessions": sessions,
                "retention_days": retention,
                "trigger": trigger,
            }

    async def prune_media_now(
        self, *, days: int | None = None, trigger: str = "manual"
    ) -> dict[str, Any]:
        """Delete locally saved media files older than the configured window."""
        media = getattr(self.plugin, "media", None)
        if media is None:
            return {"ok": False, "reason": "media service unavailable"}
        keep = self.media_keep_days if days is None else max(0, int(days))
        result = await media.prune(keep_days=keep)
        now = time.time()
        self._last_media_prune_at = now
        await self.plugin.store.set_meta("last_media_prune_at", str(now))
        result["trigger"] = trigger
        return result

    def _prune_backup_files(self) -> int:
        if not self.backup_dir.exists():
            return 0
        cutoff = time.time() - self.backup_keep_days * 86400
        removed = 0
        for path in self.backup_dir.glob("archive_backup_*.db"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def stats(self) -> dict[str, Any]:
        files = []
        if self.backup_dir.exists():
            for path in sorted(self.backup_dir.glob("archive_backup_*.db"), reverse=True):
                try:
                    files.append(
                        {
                            "name": path.name,
                            "size_bytes": path.stat().st_size,
                            "mtime": path.stat().st_mtime,
                        }
                    )
                except OSError:
                    continue
        return {
            "backup_enabled": self.enabled,
            "backup_keep_days": self.backup_keep_days,
            "retention_days": self.retention_days,
            "audit_keep_days": self.audit_keep_days,
            "max_messages": self.max_messages,
            "max_db_mb": self.max_db_mb,
            "auto_compact": self.auto_compact,
            "maintenance_hour": self.maintenance_hour,
            "media_keep_days": self.media_keep_days,
            "media_dir": str(getattr(getattr(self.plugin, "media", None), "media_dir", "")),
            "last_backup_at": self._last_backup_at,
            "last_prune_at": self._last_prune_at,
            "last_audit_prune_at": self._last_audit_prune_at,
            "last_media_prune_at": self._last_media_prune_at,
            "backups": files[:20],
            "backup_dir": str(self.backup_dir),
        }
