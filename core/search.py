"""Hybrid BM25 + window-embedding retrieval with LivingMemory access rules."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable

import numpy as np
from astrbot.api import logger
from astrbot.core.provider.provider import RerankProvider

from .access import LMPolicy
from .config import cfg
from .persona import resolve_persona_id
from .sender import row_sender_label, sender_label
from .text import (
    fts_match_query,
    format_ts,
    sha1_text,
    truncate,
)


@dataclass
class ArchiveHit:
    message_id: int
    session_id: str
    session_type: str
    group_id: str
    role: str
    sender_id: str
    sender_name: str
    sender_identity: str
    content: str
    timestamp: float
    score: float = 0.0
    matched_by: set[str] = field(default_factory=set)
    aggregated: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class SearchResponse:
    count: int
    scope: str
    results: list[dict[str, Any]]
    text: str
    cross_session: bool = False
    error: str = ""


class ArchiveSearch:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self._vectors_lock = asyncio.Lock()
        self._matrix: np.ndarray | None = None
        self._index: Any = None
        self._index_ids: list[int] = []
        self._window_ids: list[int] = []
        self._windows: dict[int, dict[str, Any]] = {}
        self._vector_dirty = True

    def invalidate_vectors(self) -> None:
        self._vector_dirty = True

    async def _ensure_vectors(self) -> None:
        if not self._vector_dirty:
            return
        async with self._vectors_lock:
            if not self._vector_dirty:
                return
            rows = await self.plugin.store.load_vectors()
            vectors: list[np.ndarray] = []
            ids: list[int] = []
            windows: dict[int, dict[str, Any]] = {}
            target_dim = 0
            for window_id, blob, dim in rows:
                if not blob:
                    continue
                try:
                    arr = np.frombuffer(blob, dtype=np.float32)
                except Exception:
                    continue
                if arr.size == 0:
                    continue
                if target_dim and arr.size != target_dim:
                    continue
                norm = float(np.linalg.norm(arr))
                if norm <= 0:
                    continue
                target_dim = arr.size
                vectors.append(arr / norm)
                ids.append(int(window_id))
            if vectors:
                self._matrix = np.vstack(vectors)
                self._window_ids = ids
                self._index = None
                self._index_ids = []
                try:
                    ann_enabled = bool(cfg(self.plugin.config, "search.ann_enabled", True))
                    ann_min = max(100, int(cfg(self.plugin.config, "search.ann_min_vectors", 1000)))
                except (TypeError, ValueError):
                    ann_enabled, ann_min = True, 1000
                if ann_enabled and len(ids) >= ann_min:
                    try:
                        import faiss

                        index = faiss.IndexHNSWFlat(int(self._matrix.shape[1]), 32)
                        try:
                            index.hnsw.efSearch = max(
                                16, int(cfg(self.plugin.config, "search.ann_ef_search", 64))
                            )
                        except Exception:
                            pass
                        index.add(self._matrix)
                        self._index = index
                        self._index_ids = ids
                        logger.info(
                            f"[LivingArchive] ANN 索引已启用: {len(ids)} 个窗口, dim={self._matrix.shape[1]}"
                        )
                    except Exception as exc:
                        logger.debug(f"[LivingArchive] ANN 索引不可用，回退 numpy: {exc}")
                detailed = await self.plugin.store.get_windows(ids)
                windows = {int(row["id"]): dict(row) for row in detailed}
            else:
                self._matrix = None
                self._index = None
                self._index_ids = []
                self._window_ids = []
                windows = {}
            self._windows = windows
            self._vector_dirty = False

    def _resolve_rerank_provider(self) -> RerankProvider | None:
        provider_id = str(cfg(self.plugin.config, "search.rerank_provider_id", "") or "").strip()
        context = getattr(self.plugin, "context", None)
        if context is None:
            return None
        try:
            if provider_id:
                provider = context.get_provider_by_id(provider_id)
                return provider if isinstance(provider, RerankProvider) else None
            manager = getattr(context, "provider_manager", None)
            inst_map = getattr(manager, "inst_map", None)
            if isinstance(inst_map, dict):
                for provider in inst_map.values():
                    if isinstance(provider, RerankProvider):
                        return provider
        except Exception:
            return None
        return None

    async def _rerank_hits(self, query: str, hits: list[ArchiveHit]) -> list[ArchiveHit]:
        if not bool(cfg(self.plugin.config, "search.rerank_enabled", False)):
            return hits
        if len(hits) < 2:
            return hits
        provider = self._resolve_rerank_provider()
        if provider is None:
            return hits
        try:
            candidates = max(2, int(cfg(self.plugin.config, "search.rerank_candidates", 20)))
        except (TypeError, ValueError):
            candidates = 20
        subset = hits[:candidates]
        documents = [
            f"{hit.sender_name or hit.sender_id}: {hit.content}"[:1000] for hit in subset
        ]
        try:
            results = await provider.rerank(query, documents, top_n=len(subset))
        except Exception as exc:
            logger.debug(f"[LivingArchive] rerank failed: {exc}")
            return hits
        if not results:
            return hits
        reordered: list[ArchiveHit] = []
        seen: set[int] = set()
        for result in results:
            try:
                index = int(result.index)
            except Exception:
                continue
            if 0 <= index < len(subset) and index not in seen:
                hit = subset[index]
                hit.score = float(result.relevance_score)
                hit.matched_by.add("rerank")
                reordered.append(hit)
                seen.add(index)
        if not reordered:
            return hits
        reordered.extend(hit for index, hit in enumerate(subset) if index not in seen)
        reordered.extend(hits[candidates:])
        return reordered

    async def _vector_candidates(self, query: str, top_n: int) -> list[tuple[int, int]]:
        """Return (window_id, rank) pairs."""
        if not self.plugin.embedding.enabled:
            return []
        await self._ensure_vectors()
        if self._matrix is None or not self._window_ids:
            return []
        qvec = await self.plugin.embedding.embed_query(query)
        if qvec is None:
            return []
        if qvec.size != self._matrix.shape[1]:
            return []
        if self._index is not None and self._index_ids:
            count = min(max(1, top_n), len(self._index_ids))
            try:
                _, indices = self._index.search(qvec.reshape(1, -1), count)
            except Exception as exc:
                logger.debug(f"[LivingArchive] ANN 查询失败，回退 numpy: {exc}")
            else:
                result: list[tuple[int, int]] = []
                for rank, index in enumerate(indices[0]):
                    idx = int(index)
                    if 0 <= idx < len(self._index_ids):
                        result.append((self._index_ids[idx], rank + 1))
                if result:
                    return result
        scores = self._matrix @ qvec
        count = min(max(1, top_n), len(scores))
        idx = np.argpartition(-scores, count - 1)[:count]
        idx = idx[np.argsort(-scores[idx])]
        return [(self._window_ids[int(i)], rank + 1) for rank, i in enumerate(idx)]

    def _row_to_hit(self, row: Any) -> ArchiveHit:
        return ArchiveHit(
            message_id=int(row["id"]),
            session_id=str(row["session_id"]),
            session_type=str(row["session_type"] or ""),
            group_id=str(row["group_id"] or ""),
            role=str(row["role"] or "user"),
            sender_id=str(row["sender_id"] or ""),
            sender_name=str(row["sender_name"] or ""),
            sender_identity=str(row["sender_identity"] or ""),
            content=str(row["content"] or ""),
            timestamp=float(row["timestamp"] or 0),
        )

    @staticmethod
    def _content_tokens(text: str) -> set[str]:
        normalized = re.sub(r"\s+", "", str(text or "").casefold())
        if len(normalized) < 2:
            return {normalized} if normalized else set()
        return {normalized[i : i + 2] for i in range(len(normalized) - 1)}

    @classmethod
    def _similarity(cls, left: str, right: str) -> float:
        a = cls._content_tokens(left)
        b = cls._content_tokens(right)
        if not a or not b:
            return 0.0
        return len(a & b) / len(a | b)

    def _mmr_order(self, hits: list[ArchiveHit], limit: int) -> list[ArchiveHit]:
        try:
            lam = float(cfg(self.plugin.config, "search.mmr_lambda", 0.7))
        except (TypeError, ValueError):
            lam = 0.7
        if lam >= 0.999 or len(hits) < 3:
            return hits
        pool = list(hits[: max(limit * 4, 20)])
        max_score = max((max(0.0, hit.score) for hit in pool), default=1.0) or 1.0
        selected: list[ArchiveHit] = []
        remaining = pool[:]
        while remaining and len(selected) < max(limit * 3, 10):
            best = None
            best_value = -1e9
            for hit in remaining:
                relevance = max(0.0, hit.score) / max_score
                redundancy = max(
                    (self._similarity(hit.content, chosen.content) for chosen in selected),
                    default=0.0,
                )
                value = lam * relevance - (1.0 - lam) * redundancy
                if value > best_value:
                    best_value = value
                    best = hit
            if best is None:
                break
            selected.append(best)
            remaining.remove(best)
        selected.extend(remaining)
        return selected

    def _aggregate(
        self,
        selected: list[ArchiveHit],
        candidates: list[ArchiveHit],
        limit: int,
    ) -> None:
        if not bool(cfg(self.plugin.config, "search.aggregate_enabled", True)):
            return
        try:
            threshold = float(cfg(self.plugin.config, "search.aggregate_similarity", 0.62))
            window_seconds = max(1, int(cfg(self.plugin.config, "search.aggregate_window_hours", 6))) * 3600
            max_items = max(1, min(20, int(cfg(self.plugin.config, "search.aggregate_max", 5))))
        except (TypeError, ValueError):
            threshold, window_seconds, max_items = 0.62, 21600, 5
        used = {hit.message_id for hit in selected}
        for hit in selected[:limit]:
            if len(hit.content.strip()) < 6:
                continue
            matches: list[dict[str, Any]] = []
            for candidate in candidates:
                if candidate.message_id in used or candidate.message_id == hit.message_id:
                    continue
                if abs(candidate.timestamp - hit.timestamp) > window_seconds:
                    continue
                if self._similarity(hit.content, candidate.content) < threshold:
                    continue
                used.add(candidate.message_id)
                matches.append(
                    {
                        "message_id": candidate.message_id,
                        "sender": candidate.sender_name or candidate.sender_id,
                        "sender_id": candidate.sender_id,
                        "sender_label": sender_label(
                            candidate.sender_name, candidate.sender_id
                        ),
                        "timestamp": format_ts(candidate.timestamp),
                        "content": candidate.content,
                    }
                )
                if len(matches) >= max_items:
                    break
            hit.aggregated = matches

    async def search(
        self,
        event: Any,
        query: str,
        *,
        limit: int = 5,
        sender: str = "",
        after: str = "",
        before: str = "",
        context_messages: int = 2,
    ) -> SearchResponse:
        query = str(query or "").strip()
        if not query:
            return SearchResponse(0, "session", [], "", error="query is empty")
        policy: LMPolicy = self.plugin.policy.get()
        current_session = str(getattr(event, "unified_msg_origin", "") or "")
        group_id = ""
        try:
            group_id = str(event.get_group_id() or "")
        except Exception:
            group_id = ""
        if policy.is_blacklisted(current_session, group_id):
            return SearchResponse(
                0,
                policy.mode,
                [],
                "",
                error="current session is in LivingMemory blacklist",
            )
        mode = policy.mode
        if mode == "legacy":
            mode = "session" if policy.use_session_filtering else "global"
        isolated = policy.is_isolated(current_session)
        effective_mode = "session" if isolated else mode
        platform = ""
        try:
            platform = str(event.get_platform_name() or "")
        except Exception:
            platform = ""
        viewer_identity = ""
        viewer_id = ""
        try:
            viewer_id = str(event.get_sender_id() or "")
        except Exception:
            viewer_id = ""
        try:
            viewer_identity = policy.identity(
                platform,
                viewer_id,
                str(event.get_sender_name() or ""),
            )
        except Exception:
            viewer_identity = ""
        current_persona: str | None = None
        if policy.use_persona_filtering:
            try:
                current_persona = await resolve_persona_id(self.plugin.context, event)
            except Exception:
                current_persona = None
        allowed_sessions: set[str] = set()
        if effective_mode == "user" and viewer_identity:
            allowed_sessions = set(
                await self.plugin.store.allowed_session_ids(
                    viewer_identity, platform, ignore_platform=policy.ignore_platform
                )
            )
            allowed_sessions.add(current_session)
            allowed_sessions = {
                item for item in allowed_sessions if not policy.is_isolated(item)
            }

        blacklist_sessions: list[str] = []
        blacklist_groups: list[str] = []
        for entry in policy.blacklist:
            item = str(entry).strip()
            if not item:
                continue
            if ":" in item:
                blacklist_sessions.append(item)
            else:
                blacklist_groups.append(item)
        if not isolated:
            blacklist_sessions.extend(policy.isolated_sessions)

        def persona_ok(row: Any) -> bool:
            if not policy.use_persona_filtering or not current_persona:
                return True
            persona = str(row["persona_id"] or "") if "persona_id" in row.keys() else ""
            # Empty persona is a legacy row captured before persona tracking.
            return persona == current_persona or persona == ""

        def visible(row: Any) -> bool:
            session = str(row["session_id"])
            if policy.is_blacklisted(session, str(row["group_id"] or "")):
                return False
            if policy.is_isolated(session) and session != current_session:
                return False
            if not persona_ok(row):
                return False
            if effective_mode == "session":
                return session == current_session
            if effective_mode == "user":
                if session == current_session:
                    return True
                if session not in allowed_sessions:
                    return False
                return (
                    str(row["sender_identity"] or "") == viewer_identity
                    or str(row["sender_id"] or "") == viewer_id
                    or str(row["role"] or "") == "assistant"
                )
            return True

        after_ts = _parse_time_bound(after, end=False)
        before_ts = _parse_time_bound(before, end=True)
        sender_l = sender.strip().casefold()
        sender_resolution = None
        sender_ids: set[str] = set()
        if sender_l:
            # Resolve once: account ids + every nickname this account has used.
            try:
                sender_resolution = await self.plugin.store.resolve_sender(sender)
                sender_ids = {str(item) for item in sender_resolution.ids}
            except Exception:
                sender_resolution = None
                sender_ids = set()

        def matches_filters(row: Any) -> bool:
            ts = float(row["timestamp"] or 0)
            if after_ts is not None and ts < after_ts:
                return False
            if before_ts is not None and ts > before_ts:
                return False
            if sender_l:
                row_id = str(row["sender_id"] or "")
                if sender_ids:
                    return row_id in sender_ids
                candidates = (
                    str(row["sender_name"] or "").casefold(),
                    str(row["sender_id"] or "").casefold(),
                    str(row["sender_identity"] or "").casefold(),
                )
                if not any(sender_l in item for item in candidates if item):
                    return False
            return True

        try:
            limit = max(1, min(20, int(limit or 5)))
        except (TypeError, ValueError):
            limit = 5
        bm25_limit = max(10, int(cfg(self.plugin.config, "search.bm25_candidates", 80)))
        vector_limit = max(5, int(cfg(self.plugin.config, "search.vector_candidates", 40)))

        scores: dict[int, float] = {}
        hits: dict[int, ArchiveHit] = {}
        routes: dict[int, set[str]] = {}
        try:
            rrf_k = max(1.0, float(cfg(self.plugin.config, "search.rrf_k", 60)))
            bm25_weight = max(0.0, float(cfg(self.plugin.config, "search.bm25_weight", 1.0)))
            exact_weight = max(0.0, float(cfg(self.plugin.config, "search.exact_weight", 1.2)))
            vector_weight = max(0.0, float(cfg(self.plugin.config, "search.vector_weight", 0.9)))
        except (TypeError, ValueError):
            rrf_k, bm25_weight, exact_weight, vector_weight = 60.0, 1.0, 1.2, 0.9

        def add(row: Any, rank: int, route: str, weight: float = 1.0) -> None:
            if not visible(row) or not matches_filters(row):
                return
            mid = int(row["id"])
            hits[mid] = self._row_to_hit(row)
            scores[mid] = scores.get(mid, 0.0) + weight / (rrf_k + max(1, rank))
            routes.setdefault(mid, set()).add(route)

        match = fts_match_query(query)
        session_filter: list[str] | None = None
        if effective_mode == "session":
            session_filter = [current_session]
        elif effective_mode == "user":
            session_filter = sorted(allowed_sessions)
        for rank, row in enumerate(
            await self.plugin.store.search_fts(
                match,
                bm25_limit,
                session_filter,
                exclude_sessions=blacklist_sessions,
                exclude_groups=blacklist_groups,
            ),
            1,
        ):
            add(row, rank, "bm25", weight=bm25_weight)

        for rank, row in enumerate(
            await self.plugin.store.search_exact(
                query,
                min(40, bm25_limit),
                session_filter,
                exclude_sessions=blacklist_sessions,
                exclude_groups=blacklist_groups,
            ),
            1,
        ):
            add(row, rank, "exact", weight=exact_weight)

        cross_session = False
        try:
            vector_candidates = await self._vector_candidates(query, vector_limit)
        except Exception as exc:
            logger.warning(f"[LivingArchive] 向量检索失败，降级为关键词检索: {type(exc).__name__}: {exc}")
            vector_candidates = []
        for window_id, rank in vector_candidates:
            window = self._windows.get(window_id)
            if not window:
                continue
            try:
                rows = await self.plugin.store.messages_in_range(
                    str(window["session_id"]),
                    int(window["start_msg_id"]),
                    int(window["end_msg_id"]),
                )
            except Exception:
                continue
            for row in rows:
                add(row, rank, "vector", weight=vector_weight)

        if not hits:
            return SearchResponse(0, mode, [], "", error="no matching messages")

        # Exact-phrase / identity / time / sender boosts.
        query_l = query.casefold()
        try:
            time_decay_days = max(0, int(cfg(self.plugin.config, "search.time_decay_days", 30)))
            sender_boost = max(0.0, float(cfg(self.plugin.config, "search.sender_boost", 0.01)))
            current_weight = max(0.0, float(cfg(self.plugin.config, "search.current_session_weight", 0.003)))
        except (TypeError, ValueError):
            time_decay_days, sender_boost, current_weight = 30, 0.01, 0.003
        now = time.time()
        for mid, hit in hits.items():
            content_l = hit.content.casefold()
            if query_l and query_l in content_l:
                scores[mid] = scores.get(mid, 0.0) + 0.02
            if query_l and query_l == hit.sender_id.casefold():
                scores[mid] = scores.get(mid, 0.0) + 0.03
            if sender_boost and (
                (hit.sender_name and hit.sender_name.casefold() in query_l)
                or (hit.sender_id and hit.sender_id.casefold() in query_l)
            ):
                scores[mid] = scores.get(mid, 0.0) + sender_boost
            if hit.session_id == current_session:
                scores[mid] = scores.get(mid, 0.0) + current_weight
            if time_decay_days > 0 and hit.timestamp > 0:
                age_days = max(0.0, (now - hit.timestamp) / 86400.0)
                scores[mid] = scores.get(mid, 0.0) * (0.5 ** (age_days / time_decay_days))
            hit.score = scores[mid]
            hit.matched_by = routes.get(mid, set())

        ordered = sorted(hits.values(), key=lambda h: (-h.score, -h.timestamp))[: max(limit * 3, limit)]
        ordered = await self._rerank_hits(query, ordered)
        ordered = self._mmr_order(ordered, limit)
        selected: list[ArchiveHit] = []
        selected_context: dict[int, list[Any]] = {}
        covered: set[int] = set()
        context_before = max(0, int(cfg(self.plugin.config, "search.context_before", context_messages)))
        context_after = max(0, int(cfg(self.plugin.config, "search.context_after", context_messages)))
        for hit in ordered:
            if len(selected) >= limit:
                break
            if hit.message_id in covered:
                continue
            context_rows = await self.plugin.store.get_context(
                hit.session_id,
                hit.message_id,
                context_before,
                context_after,
            )
            visible_context = [row for row in context_rows if visible(row)]
            if not visible_context:
                visible_context = await self.plugin.store.get_messages([hit.message_id])
            if not visible_context:
                continue
            selected.append(hit)
            selected_context[hit.message_id] = visible_context
            covered.update(int(row["id"]) for row in visible_context)
            if hit.session_id != current_session:
                cross_session = True

        self._aggregate(selected, ordered, limit)

        results: list[dict[str, Any]] = []
        blocks: list[str] = []
        for hit in selected:
            visible_context = selected_context.get(hit.message_id) or []
            lines = []
            for row in visible_context:
                ts = format_ts(float(row["timestamp"] or 0))
                mark = "▶ " if int(row["id"]) == hit.message_id else ""
                lines.append(f"{mark}[{ts}] {row_sender_label(row)}: {row['content']}")
            block = "\n".join(lines)
            if hit.aggregated:
                names = []
                for item in hit.aggregated:
                    name = str(item.get("sender_label") or item.get("sender") or "未知")
                    if name not in names:
                        names.append(name)
                block += f"\n（同类重复：{('、'.join(names[:6]))} 等 {len(hit.aggregated)} 条）"
            blocks.append(block)
            results.append(
                {
                    "message_id": hit.message_id,
                    "session_id": hit.session_id,
                    "timestamp": format_ts(hit.timestamp),
                    "sender": hit.sender_name or hit.sender_id,
                    "sender_id": hit.sender_id,
                    "sender_label": sender_label(hit.sender_name, hit.sender_id),
                    "content": hit.content,
                    "context": [
                        {
                            "message_id": int(row["id"]),
                            "timestamp": format_ts(float(row["timestamp"] or 0)),
                            "sender": row["sender_name"] or row["sender_id"],
                            "sender_id": str(row["sender_id"] or ""),
                            "sender_label": row_sender_label(row),
                            "content": row["content"],
                        }
                        for row in visible_context
                    ],
                    "score": round(hit.score, 6),
                    "matched_by": sorted(hit.matched_by),
                    "aggregated_count": len(hit.aggregated),
                    "aggregated": hit.aggregated,
                }
            )

        header = f"【原文证据｜{effective_mode} 作用域】"
        if cross_session:
            header += " 含跨会话记录"
        if sender_resolution is not None and sender_resolution.ambiguous:
            labels = "、".join(ref.label for ref in sender_resolution.refs[:6])
            header += f"\n（发送者「{sender}」匹配 {len(sender_resolution.ids)} 个账号：{labels}）"
        text = header + "\n\n" + "\n\n".join(blocks)
        max_chars = max(300, int(cfg(self.plugin.config, "search.max_chars", 1500)))
        text = truncate(text, max_chars)
        return SearchResponse(
            count=len(results),
            scope=effective_mode,
            results=results,
            text=text,
            cross_session=cross_session,
        )

    @staticmethod
    def _session_group(session_id: str) -> str:
        return session_id.rsplit(":", 1)[-1] if "GroupMessage" in session_id else ""

    async def _range_scope(self, event: Any, session_id: str = "") -> dict[str, Any]:
        policy: LMPolicy = self.plugin.policy.get()
        current_session = str(getattr(event, "unified_msg_origin", "") or "")
        target = str(session_id or current_session or "").strip()
        if not target:
            return {"error": "session_id is empty"}
        if policy.is_blacklisted(target, self._session_group(target)):
            return {"error": "session is in LivingMemory blacklist"}
        mode = policy.mode
        if mode == "legacy":
            mode = "session" if policy.use_session_filtering else "global"
        isolated = policy.is_isolated(current_session)
        effective_mode = "session" if isolated else mode
        if policy.is_isolated(target) and target != current_session:
            return {"error": "session is isolated"}
        if effective_mode == "session" and target != current_session:
            return {"error": "session scope only allows the current session"}
        platform = ""
        try:
            platform = str(event.get_platform_name() or "")
        except Exception:
            platform = ""
        viewer = ""
        viewer_id = ""
        try:
            viewer_id = str(event.get_sender_id() or "")
        except Exception:
            viewer_id = ""
        try:
            viewer = policy.identity(
                platform,
                viewer_id,
                str(event.get_sender_name() or ""),
            )
        except Exception:
            pass
        user_cross = False
        if effective_mode == "user" and target != current_session:
            if not viewer:
                return {"error": "user identity is unavailable"}
            allowed = set(
                await self.plugin.store.allowed_session_ids(
                    viewer, platform, ignore_platform=policy.ignore_platform
                )
            )
            if target not in allowed:
                return {"error": "session is not allowed for this user"}
            user_cross = True
        current_persona: str | None = None
        if policy.use_persona_filtering:
            try:
                current_persona = await resolve_persona_id(self.plugin.context, event)
            except Exception:
                current_persona = None

        def visible(row: Any) -> bool:
            session = str(row["session_id"])
            if policy.is_blacklisted(session, str(row["group_id"] or "")):
                return False
            if policy.is_isolated(session) and session != current_session:
                return False
            if policy.use_persona_filtering and current_persona:
                persona = str(row["persona_id"] or "") if "persona_id" in row.keys() else ""
                if persona not in (current_persona, ""):
                    return False
            if user_cross:
                return (
                    str(row["sender_identity"] or "") == viewer
                    or str(row["sender_id"] or "") == viewer_id
                    or str(row["role"] or "") == "assistant"
                )
            return True

        return {
            "policy": policy,
            "mode": mode,
            "effective_mode": effective_mode,
            "current_session": current_session,
            "session_id": target,
            "viewer": viewer,
            "user_cross": user_cross,
            "visible": visible,
        }

    async def range_stats(
        self,
        event: Any,
        *,
        session_id: str = "",
        after: str = "",
        before: str = "",
        sender: str = "",
        bucket: str = "",
    ) -> dict[str, Any]:
        scope = await self._range_scope(event, session_id)
        if scope.get("error"):
            return {"ok": False, "error": scope["error"]}
        after_ts = _parse_time_bound(after, end=False)
        before_ts = _parse_time_bound(before, end=True)
        rows = await self.plugin.store.range_messages(
            session_id=scope["session_id"],
            start_ts=after_ts,
            end_ts=before_ts,
            sender=sender,
        )
        visible_rows = [row for row in rows if scope["visible"](row)]
        # Aggregate by canonical account id: nickname changes must not split a
        # sender, and shared nicknames must not merge different accounts.
        sender_stats: dict[str, dict[str, Any]] = {}
        for row in visible_rows:
            sid = str(row["sender_id"] or "")
            key = sid or f"name:{row['sender_name'] or '未知'}"
            entry = sender_stats.setdefault(
                key,
                {
                    "sender_id": sid,
                    "label": row_sender_label(row),
                    "name": str(row["sender_name"] or ""),
                    "count": 0,
                    "names": set(),
                    "last_ts": 0.0,
                },
            )
            entry["count"] += 1
            name = str(row["sender_name"] or "")
            if name:
                entry["names"].add(name)
            ts = float(row["timestamp"] or 0)
            if ts >= float(entry["last_ts"]):
                entry["last_ts"] = ts
                entry["label"] = row_sender_label(row)
                entry["name"] = name
        senders = Counter({key: int(entry["count"]) for key, entry in sender_stats.items()})
        roles = Counter(str(row["role"] or "user") for row in visible_rows)
        first = visible_rows[0] if visible_rows else None
        last = visible_rows[-1] if visible_rows else None
        session_counts = {
            item["session_id"]: item["count"]
            for item in await self.plugin.store.session_message_counts()
        }
        bucket_name = str(bucket or "").strip().lower()
        buckets: list[dict[str, Any]] = []
        if bucket_name in ("hour", "day") and visible_rows:
            fmt = "%Y-%m-%d %H:00" if bucket_name == "hour" else "%Y-%m-%d"
            counts: Counter[str] = Counter()
            for row in visible_rows:
                stamp = datetime.fromtimestamp(float(row["timestamp"] or 0)).strftime(fmt)
                counts[stamp] += 1
            buckets = [
                {"bucket": key, "count": counts.get(key, 0)}
                for key in sorted(counts)
            ]
        sender_match: dict[str, Any] | None = None
        if sender:
            try:
                sender_match = (
                    await self.plugin.store.resolve_sender(sender)
                ).to_dict()
            except Exception:
                sender_match = None
        return {
            "ok": True,
            "session_id": scope["session_id"],
            "scope": scope["effective_mode"],
            "after": after,
            "before": before,
            "sender": sender,
            "sender_match": sender_match,
            "bucket": bucket_name if bucket_name in ("hour", "day") else "",
            "total": len(visible_rows),
            "archive_total": int(session_counts.get(scope["session_id"], 0)),
            "first": format_ts(float(first["timestamp"])) if first else "",
            "last": format_ts(float(last["timestamp"])) if last else "",
            "unique_senders": len(senders),
            "top_senders": [
                {
                    "sender": sender_stats[key]["name"] or sender_stats[key]["label"],
                    "sender_id": sender_stats[key]["sender_id"],
                    "label": sender_stats[key]["label"],
                    "count": count,
                    "names": sorted(sender_stats[key]["names"]),
                }
                for key, count in senders.most_common(10)
            ],
            "roles": dict(roles),
            "characters": sum(len(str(row["content"] or "")) for row in visible_rows),
            "buckets": buckets,
        }

    async def range_messages(
        self,
        event: Any,
        *,
        session_id: str = "",
        after: str = "",
        before: str = "",
        sender: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        scope = await self._range_scope(event, session_id)
        if scope.get("error"):
            return {"ok": False, "error": scope["error"], "messages": []}
        after_ts = _parse_time_bound(after, end=False)
        before_ts = _parse_time_bound(before, end=True)
        try:
            limit = max(1, min(200, int(limit or 50)))
            offset = max(0, int(offset or 0))
        except (TypeError, ValueError):
            limit, offset = 50, 0
        rows = await self.plugin.store.range_messages(
            session_id=scope["session_id"],
            start_ts=after_ts,
            end_ts=before_ts,
            sender=sender,
        )
        visible_rows = [row for row in rows if scope["visible"](row)]
        subset = visible_rows[offset : offset + limit]
        messages = [
            {
                "message_id": int(row["id"]),
                "timestamp": format_ts(float(row["timestamp"] or 0)),
                "role": str(row["role"] or "user"),
                "sender": str(row["sender_name"] or row["sender_id"] or "未知"),
                "sender_id": str(row["sender_id"] or ""),
                "sender_label": row_sender_label(row),
                "content": str(row["content"] or ""),
            }
            for row in subset
        ]
        return {
            "ok": True,
            "session_id": scope["session_id"],
            "scope": scope["effective_mode"],
            "total": len(visible_rows),
            "returned": len(messages),
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(messages) < len(visible_rows),
            "messages": messages,
        }

    async def read(
        self,
        event: Any,
        message_id: int,
        *,
        before: int | None = None,
        after: int | None = None,
    ) -> SearchResponse:
        policy: LMPolicy = self.plugin.policy.get()
        current_session = str(getattr(event, "unified_msg_origin", "") or "")
        group_id = ""
        try:
            group_id = str(event.get_group_id() or "")
        except Exception:
            group_id = ""
        if policy.is_blacklisted(current_session, group_id):
            return SearchResponse(0, policy.mode, [], "", error="current session is in LivingMemory blacklist")
        rows = await self.plugin.store.get_messages([int(message_id)])
        if not rows:
            return SearchResponse(0, policy.mode, [], "", error="message not found")
        row = rows[0]
        mode = policy.mode
        if mode == "legacy":
            mode = "session" if policy.use_session_filtering else "global"
        isolated = policy.is_isolated(current_session)
        effective_mode = "session" if isolated else mode
        platform = ""
        try:
            platform = str(event.get_platform_name() or "")
        except Exception:
            platform = ""
        viewer_identity = ""
        viewer_id = ""
        try:
            viewer_id = str(event.get_sender_id() or "")
        except Exception:
            viewer_id = ""
        try:
            viewer_identity = policy.identity(
                platform,
                viewer_id,
                str(event.get_sender_name() or ""),
            )
        except Exception:
            viewer_identity = ""
        current_persona: str | None = None
        if policy.use_persona_filtering:
            try:
                current_persona = await resolve_persona_id(self.plugin.context, event)
            except Exception:
                current_persona = None
        allowed_sessions: set[str] = set()
        if effective_mode == "user" and viewer_identity:
            allowed_sessions = set(
                await self.plugin.store.allowed_session_ids(
                    viewer_identity, platform, ignore_platform=policy.ignore_platform
                )
            )
            allowed_sessions.add(current_session)
            allowed_sessions = {
                item for item in allowed_sessions if not policy.is_isolated(item)
            }

        def persona_ok(item: Any) -> bool:
            if not policy.use_persona_filtering or not current_persona:
                return True
            persona = str(item["persona_id"] or "") if "persona_id" in item.keys() else ""
            return persona == current_persona or persona == ""

        def visible(item: Any) -> bool:
            session = str(item["session_id"])
            if policy.is_blacklisted(session, str(item["group_id"] or "")):
                return False
            if policy.is_isolated(session) and session != current_session:
                return False
            if not persona_ok(item):
                return False
            if effective_mode == "session":
                return session == current_session
            if effective_mode == "user":
                if session == current_session:
                    return True
                if session not in allowed_sessions:
                    return False
                return (
                    str(item["sender_identity"] or "") == viewer_identity
                    or str(item["sender_id"] or "") == viewer_id
                    or str(item["role"] or "") == "assistant"
                )
            return True

        if not visible(row):
            return SearchResponse(0, effective_mode, [], "", error="message is outside the current scope")
        context_rows = await self.plugin.store.get_context(
            str(row["session_id"]),
            int(row["id"]),
            max(0, int(before if before is not None else cfg(self.plugin.config, "search.context_before", 2))),
            max(0, int(after if after is not None else cfg(self.plugin.config, "search.context_after", 2))),
        )
        visible_context = [item for item in context_rows if visible(item)]
        lines = [
            f"[{format_ts(float(item['timestamp'] or 0))}] "
            f"{row_sender_label(item)}: {item['content']}"
            for item in visible_context
        ]
        text = f"【原文记录｜{effective_mode} 作用域】\n" + "\n".join(lines)
        max_chars = max(300, int(cfg(self.plugin.config, "search.max_chars", 1500)))
        return SearchResponse(
            count=1,
            scope=effective_mode,
            results=[
                {
                    "message_id": int(row["id"]),
                    "session_id": row["session_id"],
                    "timestamp": format_ts(float(row["timestamp"] or 0)),
                    "sender": row["sender_name"] or row["sender_id"],
                    "sender_id": str(row["sender_id"] or ""),
                    "sender_label": row_sender_label(row),
                    "content": row["content"],
                }
            ],
            text=truncate(text, max_chars),
            cross_session=str(row["session_id"]) != current_session,
        )


def _parse_time_bound(value: str, *, end: bool) -> float | None:
    if not value:
        return None
    text = str(value).strip()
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
