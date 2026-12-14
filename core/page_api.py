"""Native AstrBot plugin-page API for LivingArchive."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from typing import Any, Callable

from quart import request

from .config import cfg
from .sender import row_sender_label

PLUGIN_NAME = "astrbot_plugin_livingarchive"
PAGE_API_PREFIX = f"/{PLUGIN_NAME}/page"


def _ok(data: Any = None) -> dict[str, Any]:
    return {"status": "ok", "data": data}


def _error(message: str) -> dict[str, Any]:
    return {"status": "error", "message": str(message)}


def _arg(name: str, default: str = "") -> str:
    value = request.args.get(name, default)
    return str(value).strip() if value is not None else default


def _parse_time(value: str, *, end: bool = False) -> float | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        if text.isdigit():
            num = int(text)
            return num / 1000.0 if num > 10_000_000_000 else float(num)
        if len(text) == 10:
            dt = datetime.fromisoformat(text)
        else:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        if end and " " not in text and "T" not in text:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt.timestamp()
    except Exception:
        return None


class _PageEvent:
    """Minimal event-shaped object for dashboard recall tests."""

    def __init__(self, session_id: str) -> None:
        self.unified_msg_origin = session_id
        self._extras: dict[str, Any] = {}

    def get_group_id(self) -> str:
        return self.unified_msg_origin.rsplit(":", 1)[-1] if "GroupMessage" in self.unified_msg_origin else ""

    def get_platform_name(self) -> str:
        return self.unified_msg_origin.split(":", 1)[0] if ":" in self.unified_msg_origin else "webui"

    def get_sender_id(self) -> str:
        return "page-admin"

    def get_sender_name(self) -> str:
        return "page-admin"

    def get_extra(self, key: str, default: Any = None) -> Any:
        return self._extras.get(key, default)

    def set_extra(self, key: str, value: Any) -> None:
        self._extras[key] = value


class ArchivePageApi:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    def register_routes(self) -> None:
        routes: tuple[tuple[str, Callable, list[str], str], ...] = (
            ("stats", self.stats, ["GET"], "LivingArchive stats"),
            ("sessions", self.sessions, ["GET"], "LivingArchive sessions"),
            ("senders", self.senders, ["GET"], "LivingArchive sender directory"),
            ("sender", self.sender_detail, ["GET"], "LivingArchive sender identity history"),
            ("messages", self.messages, ["GET"], "LivingArchive messages"),
            ("messages/detail", self.detail, ["GET"], "LivingArchive message detail"),
            ("export", self.export, ["GET"], "LivingArchive export"),
            ("backup", self.backup, ["POST"], "LivingArchive backup now"),
            ("restore", self.restore, ["POST"], "LivingArchive restore backup"),
            ("compact", self.compact, ["POST"], "LivingArchive compact database"),
            ("prune", self.prune, ["POST"], "LivingArchive retention prune"),
            ("settings", self.settings, ["GET"], "LivingArchive storage settings"),
            ("settings/update", self.update_settings, ["POST"], "LivingArchive update storage settings"),
            ("audit", self.audit, ["GET"], "LivingArchive tool audit"),
            ("recall/test", self.test_recall, ["POST"], "LivingArchive recall test"),
            ("range/stats", self.range_stats, ["GET"], "LivingArchive time range stats"),
            ("range/messages", self.range_messages, ["GET"], "LivingArchive time range messages"),
            ("verify", self.verify, ["GET"], "LivingArchive verify memory against raw records"),
        )
        for suffix, handler, methods, description in routes:
            self.plugin.context.register_web_api(
                f"{PAGE_API_PREFIX}/{suffix}", handler, methods, description
            )

    @property
    def ready(self) -> bool:
        return bool(getattr(self.plugin, "_initialized", False))

    def _blacklist_filters(self) -> tuple[list[str], list[str]]:
        policy = self.plugin.policy.get()
        sessions: list[str] = []
        groups: list[str] = []
        for entry in policy.blacklist:
            item = str(entry).strip()
            if not item:
                continue
            if ":" in item:
                sessions.append(item)
            else:
                groups.append(item)
        return sessions, groups

    @staticmethod
    def _serialize(row: Any, *, truncate_content: bool = True) -> dict[str, Any]:
        content = str(row["content"] or "")
        if truncate_content and len(content) > 4000:
            content = content[:3999] + "…"
        media: list[dict[str, Any]] = []
        if "media_json" in row.keys():
            try:
                parsed = json.loads(row["media_json"] or "[]")
                if isinstance(parsed, list):
                    media = [item for item in parsed if isinstance(item, dict)]
            except (TypeError, ValueError):
                media = []
        return {
            "id": int(row["id"]),
            "timestamp": float(row["timestamp"] or 0),
            "time": datetime.fromtimestamp(float(row["timestamp"] or 0)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            "session_id": str(row["session_id"] or ""),
            "session_type": str(row["session_type"] or ""),
            "group_id": str(row["group_id"] or ""),
            "role": str(row["role"] or ""),
            "persona_id": str(row["persona_id"] or "") if "persona_id" in row.keys() else "",
            "origin": str(row["origin"] or "") if "origin" in row.keys() else "",
            "sender_id": str(row["sender_id"] or ""),
            "sender_name": str(row["sender_name"] or ""),
            "sender_label": row_sender_label(row),
            "content": content,
            "content_type": str(row["content_type"] or ""),
            "reply_to": str(row["reply_to"] or ""),
            "media": media,
        }

    @property
    def maintenance(self) -> Any:
        return getattr(self.plugin, "maintenance", None)

    async def stats(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        meta = await self.plugin.store.session_meta()
        policy = self.plugin.policy.get()
        maintenance = self.maintenance.stats() if self.maintenance else {}
        official_enabled, official_max = (False, 700)
        try:
            official_enabled, official_max = self.plugin._official_history_settings()
        except Exception:
            pass
        return _ok(
            {
                "messages": meta["messages"],
                "sessions": meta["sessions"],
                "windows": meta["windows"],
                "windows_done": meta["windows_done"],
                "windows_pending": meta["windows_pending"],
                "db_bytes": meta["db_bytes"],
                "scope_mode": policy.mode,
                "blacklist_count": len(policy.blacklist),
                "isolated_count": len(policy.isolated_sessions),
                "persona_filtering": policy.use_persona_filtering,
                "embedding_model": getattr(self.plugin.embedding, "model", ""),
                "embedding_dim": getattr(self.plugin.embedding, "dim", 0),
                "embedding_mode": str(cfg(self.plugin.config, "embedding.mode", "window")),
                "official_history_enabled": official_enabled,
                "official_history_max_cnt": official_max,
                "maintenance": maintenance,
            }
        )

    async def sessions(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        sessions, groups = self._blacklist_filters()
        rows = await self.plugin.store.session_message_counts()
        result = []
        for row in rows:
            session_id = row["session_id"]
            group_id = row["group_id"]
            if self.plugin.policy.is_blacklisted(session_id, group_id):
                continue
            result.append(
                {
                    "session_id": session_id,
                    "group_id": group_id,
                    "count": row["count"],
                    "label": group_id or session_id,
                }
            )
        return _ok({"items": result, "excluded_sessions": len(sessions), "excluded_groups": len(groups)})

    async def senders(self):
        """Canonical sender directory (account id + nickname history)."""
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        query = _arg("q")
        try:
            limit = max(1, min(200, int(_arg("limit", "50") or 50)))
        except ValueError:
            limit = 50
        items = await self.plugin.store.sender_directory(query, limit=limit)
        return _ok({"items": items, "total": len(items)})

    async def sender_detail(self):
        """Identity + nickname timeline for one QQ id or nickname."""
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        target = _arg("id") or _arg("sender")
        if not target:
            return _error("缺少 id / sender 参数")
        result = await self.plugin.store.sender_history(target)
        if not result.get("ids"):
            return _error(f"未找到发送者：{target}")
        return _ok(result)

    async def messages(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        query = _arg("q")
        session_id = _arg("session_id")
        sender = _arg("sender")
        start = _parse_time(_arg("start"))
        end = _parse_time(_arg("end"), end=True)
        try:
            limit = max(1, min(200, int(_arg("limit", "30") or 30)))
        except ValueError:
            limit = 30
        try:
            offset = max(0, int(_arg("offset", "0") or 0))
        except ValueError:
            offset = 0
        exclude_sessions, exclude_groups = self._blacklist_filters()
        rows, total = await self.plugin.store.query_messages(
            session_id=session_id,
            sender=sender,
            query=query,
            start_ts=start,
            end_ts=end,
            limit=limit,
            offset=offset,
            exclude_session_ids=exclude_sessions,
            exclude_group_ids=exclude_groups,
        )
        items = []
        for row in rows:
            if self.plugin.policy.is_blacklisted(
                str(row["session_id"]), str(row["group_id"] or "")
            ):
                continue
            items.append(self._serialize(row))
        return _ok(
            {
                "items": items,
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": offset + len(items) < total,
            }
        )

    async def detail(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        try:
            message_id = int(_arg("id"))
            before = max(0, min(50, int(_arg("before", "5") or 5)))
            after = max(0, min(50, int(_arg("after", "5") or 5)))
        except ValueError:
            return _error("参数不合法")
        rows = await self.plugin.store.get_messages([message_id])
        if not rows:
            return _error("消息不存在")
        row = rows[0]
        if self.plugin.policy.is_blacklisted(
            str(row["session_id"]), str(row["group_id"] or "")
        ):
            return _error("该会话在记忆黑名单中")
        context = await self.plugin.store.get_context(
            str(row["session_id"]), message_id, before, after
        )
        items = [
            self._serialize(item)
            for item in context
            if not self.plugin.policy.is_blacklisted(
                str(item["session_id"]), str(item["group_id"] or "")
            )
        ]
        return _ok({"target": self._serialize(row), "context": items})

    async def export(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        query = _arg("q")
        session_id = _arg("session_id")
        sender = _arg("sender")
        start = _parse_time(_arg("start"))
        end = _parse_time(_arg("end"), end=True)
        exclude_sessions, exclude_groups = self._blacklist_filters()
        rows, total = await self.plugin.store.query_messages(
            session_id=session_id,
            sender=sender,
            query=query,
            start_ts=start,
            end_ts=end,
            limit=5000,
            offset=0,
            exclude_session_ids=exclude_sessions,
            exclude_group_ids=exclude_groups,
        )
        items = []
        for row in rows:
            if self.plugin.policy.is_blacklisted(
                str(row["session_id"]), str(row["group_id"] or "")
            ):
                continue
            items.append(self._serialize(row, truncate_content=False))
        return _ok({"items": items, "total": total, "returned": len(items)})

    async def backup(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        if self.maintenance is None:
            return _error("维护模块未就绪")
        result = await self.maintenance.backup_now(trigger="manual")
        return _ok(result) if result.get("ok") else _error(result.get("error") or result.get("reason") or "备份失败")

    async def compact(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        try:
            result = await self.plugin.store.compact()
        except Exception as exc:
            return _error(f"压缩失败: {exc}")
        return _ok(result)

    async def restore(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        maintenance = self.maintenance
        if maintenance is None:
            return _error("维护模块未就绪")
        body = await request.get_json(silent=True) or {}
        name = str(body.get("name") or "").strip()
        if not name or "/" in name or "\\" in name or not name.endswith(".db"):
            return _error("备份文件名无效")
        target = (maintenance.backup_dir / name).resolve()
        if target.parent != maintenance.backup_dir.resolve() or not target.exists():
            return _error("备份不存在")
        self.plugin.embedding.pause()
        try:
            safety = await maintenance.backup_now(trigger="pre-restore")
            if not safety.get("ok"):
                return _error("恢复前备份失败: " + str(safety.get("error") or safety.get("reason")))
            try:
                checks = await self.plugin.store.restore_from_backup(target)
            except Exception as exc:
                return _error(f"恢复失败: {exc}")
        finally:
            self.plugin.embedding.resume()
        self.plugin.search.invalidate_vectors()
        self.plugin.embedding.kick()
        return _ok(
            {
                "restored": name,
                "safety_backup": safety.get("path"),
                "checks": checks,
            }
        )

    async def prune(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        if self.maintenance is None:
            return _error("维护模块未就绪")
        body = await request.get_json(silent=True) or {}
        days = body.get("days")
        try:
            days = int(days) if days is not None else None
        except (TypeError, ValueError):
            days = None
        result = await self.maintenance.prune_now(days=days, trigger="manual")
        return _ok(result) if result.get("ok") else _error(result.get("reason") or result.get("error") or "清理失败")

    async def settings(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        maintenance = self.maintenance.stats() if self.maintenance else {}
        return _ok(
            {
                "retention_days": maintenance.get("retention_days", 0),
                "backup_enabled": maintenance.get("backup_enabled", True),
                "backup_keep_days": maintenance.get("backup_keep_days", 7),
                "maintenance_hour": maintenance.get("maintenance_hour", 4),
                "audit_keep_days": maintenance.get("audit_keep_days", 30),
                "max_messages": maintenance.get("max_messages", 0),
                "max_db_mb": maintenance.get("max_db_mb", 0),
                "auto_compact": maintenance.get("auto_compact", True),
            }
        )

    async def update_settings(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        body = await request.get_json(silent=True) or {}
        try:
            retention = max(0, min(36500, int(body.get("retention_days", 0))))
            backup_keep = max(1, min(3650, int(body.get("backup_keep_days", 7))))
            maintenance_hour = int(body.get("maintenance_hour", 4))
            if maintenance_hour < -1 or maintenance_hour > 23:
                raise ValueError
            audit_keep = max(0, min(3650, int(body.get("audit_keep_days", 30))))
            max_messages = max(0, int(body.get("max_messages", 0)))
            max_db_mb = max(0, min(102400, int(body.get("max_db_mb", 0))))
        except (TypeError, ValueError):
            return _error("设置必须是整数（维护小时 -1 到 23）")
        auto_compact = bool(body.get("auto_compact", True))
        backup_enabled = bool(body.get("backup_enabled", True))
        config = self.plugin.config
        try:
            storage = config.setdefault("storage", {})
            storage["retention_days"] = retention
            storage["backup_keep_days"] = backup_keep
            storage["backup_enabled"] = backup_enabled
            storage["maintenance_hour"] = maintenance_hour
            storage["audit_keep_days"] = audit_keep
            storage["max_messages"] = max_messages
            storage["max_db_mb"] = max_db_mb
            storage["auto_compact"] = auto_compact
            save = getattr(config, "save_config_async", None)
            if callable(save):
                await save()
            else:
                save_sync = getattr(config, "save_config", None)
                if callable(save_sync):
                    save_sync()
        except Exception as exc:
            return _error(f"保存配置失败: {exc}")
        return _ok(
            {
                "retention_days": retention,
                "backup_enabled": backup_enabled,
                "backup_keep_days": backup_keep,
                "maintenance_hour": maintenance_hour,
                "audit_keep_days": audit_keep,
                "max_messages": max_messages,
                "max_db_mb": max_db_mb,
                "auto_compact": auto_compact,
            }
        )

    async def audit(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        try:
            limit = max(1, min(200, int(_arg("limit", "50") or 50)))
            offset = max(0, int(_arg("offset", "0") or 0))
        except ValueError:
            limit, offset = 50, 0
        viewer = str(_arg("viewer", "") or "")
        session = str(_arg("session", "") or "")
        error_only = str(_arg("error_only", "") or "").lower() in ("1", "true", "yes")
        rows, total = await self.plugin.store.list_audit(
            limit=limit,
            offset=offset,
            viewer=viewer,
            session=session,
            error_only=error_only,
        )
        items = []
        for row in rows:
            items.append(
                {
                    "id": int(row["id"]),
                    "ts": float(row["ts"] or 0),
                    "time": datetime.fromtimestamp(float(row["ts"] or 0)).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    "viewer_identity": str(row["viewer_identity"] or ""),
                    "current_session": str(row["current_session"] or ""),
                    "scope_mode": str(row["scope_mode"] or ""),
                    "cross_session": bool(row["cross_session"]),
                    "query_hash": str(row["query_hash"] or ""),
                    "query_text": str(row["query_text"] or ""),
                    "result_count": int(row["result_count"] or 0),
                    "latency_ms": round(float(row["latency_ms"] or 0), 1),
                    "error": str(row["error"] or ""),
                }
            )
        return _ok({"items": items, "total": total, "limit": limit, "offset": offset})

    async def test_recall(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        body = await request.get_json(silent=True) or {}
        query = str(body.get("query") or "").strip()
        if not query:
            return _error("query 不能为空")
        session_id = str(body.get("session_id") or "").strip() or "webui:Page:admin"
        try:
            limit = max(1, min(20, int(body.get("limit", 5))))
        except (TypeError, ValueError):
            limit = 5
        started = time.perf_counter()
        try:
            response = await self.plugin.search.search(
                _PageEvent(session_id),
                query,
                limit=limit,
                sender=str(body.get("sender") or ""),
                after=str(body.get("after") or ""),
                before=str(body.get("before") or ""),
                context_messages=max(0, min(20, int(body.get("context_messages", 2) or 2))),
            )
        except Exception as exc:
            return _error(f"检索失败: {exc}")
        return _ok(
            {
                "query": query,
                "session_id": session_id,
                "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
                "scope": response.scope,
                "count": response.count,
                "cross_session": response.cross_session,
                "results": response.results[:10],
                "text": response.text,
                "error": response.error,
            }
        )

    async def range_stats(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        session_id = str(_arg("session_id", "") or "").strip()
        if not session_id:
            return _error("session_id 不能为空")
        try:
            result = await self.plugin.search.range_stats(
                _PageEvent(session_id),
                session_id=session_id,
                after=str(_arg("after", "") or ""),
                before=str(_arg("before", "") or ""),
                sender=str(_arg("sender", "") or ""),
                bucket=str(_arg("bucket", "") or ""),
            )
        except Exception as exc:
            return _error(f"统计失败: {exc}")
        return _ok(result) if result.get("ok") else _error(result.get("error") or "统计失败")

    async def range_messages(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        session_id = str(_arg("session_id", "") or "").strip()
        if not session_id:
            return _error("session_id 不能为空")
        try:
            limit = max(1, min(300, int(_arg("limit", "100") or 100)))
            offset = max(0, int(_arg("offset", "0") or 0))
        except ValueError:
            limit, offset = 100, 0
        try:
            result = await self.plugin.search.range_messages(
                _PageEvent(session_id),
                session_id=session_id,
                after=str(_arg("after", "") or ""),
                before=str(_arg("before", "") or ""),
                sender=str(_arg("sender", "") or ""),
                limit=limit,
                offset=offset,
            )
        except Exception as exc:
            return _error(f"查询失败: {exc}")
        return _ok(result) if result.get("ok") else _error(result.get("error") or "查询失败")

    async def verify(self):
        if not self.ready:
            return _error("LivingArchive 尚未初始化完成")
        bridge = getattr(self.plugin, "lm_bridge", None)
        if bridge is None or not bridge.available:
            return _error("未找到 LivingMemory 数据库")
        try:
            memory_id = int(_arg("memory_id"))
        except ValueError:
            return _error("memory_id 必须是整数")
        try:
            result = await asyncio.to_thread(bridge.verify, memory_id, self.plugin.db_path)
        except Exception as exc:
            return _error(f"核对失败: {exc}")
        if not result.get("ok"):
            return _error(result.get("error") or "memory not found")
        return _ok(
            {
                "memory_id": result["memory_id"],
                "created_at": result.get("created_at"),
                "session_id": result.get("session_id"),
                "summary": result.get("summary"),
                "key_facts": result.get("key_facts") or [],
                "fact_hits": result.get("fact_hits", 0),
                "fact_total": result.get("fact_total", 0),
                "source_count": result.get("source_count", 0),
                "archive_count": result.get("archive_count", 0),
                "source": (result.get("source") or [])[:20],
                "archive": (result.get("archive") or [])[:20],
            }
        )
