"""Embedding provider resolution and the window embedding worker."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import numpy as np
from astrbot.api import logger
from astrbot.core.provider.provider import EmbeddingProvider

from .config import as_bool, cfg


class EmbeddingService:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self.provider: EmbeddingProvider | None = None
        self.model: str = ""
        self.dim: int = 0
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._paused = asyncio.Event()
        self._last_error_log = 0.0
        self._last_resolve = 0.0
        # 仅在 provider/模型/维度变化时打印“已就绪”，避免每 5 分钟刷一条 INFO
        self._logged_signature: tuple[str, int] | None = None

    @property
    def enabled(self) -> bool:
        return as_bool(cfg(self.plugin.config, "embedding.enabled", True), True)

    async def resolve(self, *, force: bool = False) -> bool:
        if not self.enabled:
            return False
        now = time.time()
        if not force and self.provider is not None and now - self._last_resolve < 300:
            return True
        self._last_resolve = now
        provider = None
        provider_id = str(cfg(self.plugin.config, "embedding.provider_id", "") or "").strip()
        try:
            if provider_id:
                provider = self.plugin.context.get_provider_by_id(provider_id)
            if provider is None:
                providers = self.plugin.context.get_all_embedding_providers()
                provider = providers[0] if providers else None
        except Exception as exc:
            logger.warning(f"[LivingArchive] 解析 Embedding Provider 失败: {exc}")
            provider = None
        if not isinstance(provider, EmbeddingProvider):
            self.provider = None
            self._logged_signature = None
            boot_wait = not getattr(self.plugin, "_providers_bootstrapped", False)
            now = time.time()
            if not boot_wait and now - self._last_error_log > 300:
                self._last_error_log = now
                logger.warning(
                    "[LivingArchive] 没有可用的 Embedding Provider；窗口会先保持 pending，"
                    "仅 BM25 检索可用"
                )
            elif boot_wait:
                logger.info("[LivingArchive] 等待宿主加载 Embedding Provider...")
            return False
        self.provider = provider
        try:
            self.model = str(
                getattr(provider, "provider_config", {}).get("id")
                if isinstance(getattr(provider, "provider_config", {}), dict)
                else getattr(provider, "provider_config", "")
            ) or provider.__class__.__name__
        except Exception:
            self.model = provider.__class__.__name__
        try:
            self.dim = int(provider.get_dim() or 0)
        except Exception:
            self.dim = 0
        signature = (self.model, self.dim)
        if signature != self._logged_signature:
            self._logged_signature = signature
            logger.info(
                f"[LivingArchive] Embedding Provider 已就绪: {self.model} (dim={self.dim or 'unknown'})"
            )
        else:
            logger.debug(
                f"[LivingArchive] Embedding Provider 复核通过: {self.model} (dim={self.dim or 'unknown'})"
            )
        return True

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if not await self.resolve():
            raise RuntimeError("no embedding provider")
        provider = self.provider
        if provider is None:
            raise RuntimeError("no embedding provider")
        try:
            batch_size = max(1, int(cfg(self.plugin.config, "embedding.batch_size", 16)))
        except (TypeError, ValueError):
            batch_size = 16
        # Prefer the host's batched API; fall back to per-text calls.
        batch_fn = getattr(provider, "get_embeddings_batch", None)
        if callable(batch_fn):
            try:
                vectors = await batch_fn(texts, batch_size=batch_size, tasks_limit=2)
                return [list(map(float, vec)) for vec in vectors]
            except Exception:
                pass
        get_many = getattr(provider, "get_embeddings", None)
        if callable(get_many):
            try:
                vectors = await get_many(texts)
                return [list(map(float, vec)) for vec in vectors]
            except Exception:
                pass
        vectors = []
        for text in texts:
            vec = await provider.get_embedding(text)
            vectors.append(list(map(float, vec)))
        return vectors

    async def embed_query(self, text: str) -> np.ndarray | None:
        if not self.enabled or not text:
            return None
        try:
            if not await self.resolve():
                return None
            provider = self.provider
            if provider is None:
                return None
            vec = await provider.get_embedding(text)
            arr = np.asarray(vec, dtype=np.float32)
            if arr.size == 0:
                return None
            norm = float(np.linalg.norm(arr))
            return arr / norm if norm > 0 else arr
        except Exception as exc:
            logger.debug(f"[LivingArchive] 查询 embedding 失败: {exc}")
            return None

    def start(self) -> None:
        if not self.enabled or self._task is not None:
            return
        self._task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._task = None

    def kick(self) -> None:
        self._wake.set()

    def pause(self) -> None:
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()
        self._wake.set()

    async def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                if self._paused.is_set():
                    await self._sleep(1)
                    continue
                if not await self.resolve():
                    await self._sleep(30)
                    continue
                batch_size = max(1, int(cfg(self.plugin.config, "embedding.batch_size", 16)))
                # The ONNX model pads every batch to its longest member.  Pull a
                # larger pending pool and group similar lengths so one long
                # window does not inflate the cost of 15 short windows.
                candidates = await self.plugin.store.pending_windows(
                    max(batch_size * 8, batch_size)
                )
                batch = sorted(
                    candidates,
                    key=lambda row: len(str(row["window_text"] or "")),
                )[:batch_size]
                if not batch:
                    await self._sleep(10)
                    continue
                texts = [str(row["window_text"]) for row in batch]
                try:
                    vectors = await self.embed_texts(texts)
                except Exception as exc:
                    for row in batch:
                        await self.plugin.store.mark_window_error(
                            int(row["id"]), f"{type(exc).__name__}: {exc}"
                        )
                    logger.warning(f"[LivingArchive] 窗口 embedding 失败: {exc}")
                    await self._sleep(10)
                    continue
                for row, vector in zip(batch, vectors):
                    arr = np.asarray(vector, dtype=np.float32)
                    dim = int(arr.size)
                    if dim <= 0:
                        await self.plugin.store.mark_window_error(
                            int(row["id"]), "empty embedding"
                        )
                        continue
                    await self.plugin.store.set_window_embedding(
                        int(row["id"]),
                        embedding=arr.tobytes(),
                        model=self.model,
                        dim=dim,
                    )
                    if not self.dim:
                        self.dim = dim
                self.plugin.search.invalidate_vectors()
                logger.debug(f"[LivingArchive] 已 embedding {len(batch)} 个窗口")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[LivingArchive] embedding worker 异常: {exc}")
                await self._sleep(10)

    async def _sleep(self, seconds: float) -> None:
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
