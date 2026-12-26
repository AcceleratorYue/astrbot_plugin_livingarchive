"""Local persistence for chat media referenced by LivingArchive.

The archive historically kept only the expiring QQ/CDN URL in the message
placeholder.  This service downloads the first occurrence of an image, voice,
video or file, stores it below the plugin data directory, and lets the capture
path write an absolute local path into the archived content instead.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import mimetypes
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .config import as_bool, cfg
from .text import truncate


class MediaService:
    """Save message media and prune expired local files."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self.data_dir = Path(str(getattr(plugin, "data_dir", ""))).resolve()
        self._warned: set[str] = set()
        # sha[:24] -> 已有媒体文件路径（跨天/跨会话同内容复用，首次使用时惰性扫描建立）
        self._blob_index: dict[str, str] | None = None
        self._index_lock = asyncio.Lock()

    # ------------------------------------------------------------------ config
    @property
    def enabled(self) -> bool:
        return as_bool(cfg(self.plugin.config, "capture.save_media", True), True)

    @property
    def media_dir(self) -> Path:
        raw = str(cfg(self.plugin.config, "capture.media_dir", "media") or "media").strip()
        path = Path(raw)
        if not path.is_absolute():
            path = self.data_dir / path
        return path.resolve()

    @property
    def keep_days(self) -> int:
        try:
            return max(0, int(cfg(self.plugin.config, "capture.media_keep_days", 30)))
        except (TypeError, ValueError):
            return 30

    @property
    def max_file_bytes(self) -> int:
        try:
            mb = max(0, int(cfg(self.plugin.config, "capture.media_max_file_mb", 50)))
        except (TypeError, ValueError):
            mb = 50
        return mb * 1024 * 1024 if mb else 0

    @property
    def timeout_seconds(self) -> float:
        try:
            return max(1.0, float(cfg(self.plugin.config, "capture.media_download_timeout_seconds", 30)))
        except (TypeError, ValueError):
            return 30.0

    # ------------------------------------------------------------------ capture
    async def save_event_media(self, event: Any) -> tuple[list[dict[str, Any]], dict[int, str]]:
        """Materialize every media component in an event.

        Returns ``(records, paths)`` where ``paths`` maps component index to the
        absolute local path used by the content placeholder.
        """
        if not self.enabled:
            return [], {}
        try:
            from astrbot.core.message.components import (  # type: ignore
                File,
                Image,
                Record,
                Video,
            )
        except Exception:
            return [], {}

        records: list[dict[str, Any]] = []
        paths: dict[int, str] = {}
        by_sha: dict[str, dict[str, Any]] = {}
        for index, component in enumerate(event.get_messages()):
            kind = self._kind(component, Image, Record, Video, File)
            if not kind:
                continue
            source = ""
            try:
                source = await asyncio.wait_for(
                    self._materialize(component, kind, File),
                    timeout=self.timeout_seconds,
                )
            except asyncio.TimeoutError:
                self._warn_once(f"timeout:{kind}", f"[LivingArchive] media download timeout: {kind}")
                continue
            except Exception as exc:
                logger.debug(f"[LivingArchive] media materialize failed ({kind}): {exc}")
                continue
            if not source:
                continue
            try:
                record = await self._store_file(Path(source), kind, component)
            except Exception as exc:
                logger.warning(f"[LivingArchive] media save failed ({kind}): {exc}")
                continue
            finally:
                self._cleanup_temp_source(source)
            if not record:
                continue
            existing = by_sha.get(record["sha256"])
            if existing is not None:
                paths[index] = existing["path"]
                continue
            by_sha[record["sha256"]] = record
            records.append(record)
            paths[index] = record["path"]
        return records, paths

    async def _materialize(self, component: Any, kind: str, file_cls: Any) -> str:
        # 非 Image 子类的自定义图片组件（如 meme_manager 的 _OneBotSticker）携带
        # base64:// 内容，没有磁盘路径，先解码为临时文件再交给 _store_file 落盘去重。
        for attr in ("file", "url"):
            raw = getattr(component, attr, None)
            if isinstance(raw, str) and raw.startswith("base64://"):
                try:
                    payload = base64.b64decode(raw[9:], validate=False)
                except Exception:
                    payload = b""
                if not payload:
                    return ""
                suffix = self._sniff_suffix(payload, kind)
                fd, tmp = tempfile.mkstemp(prefix="livingarchive_media_", suffix=suffix)
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(payload)
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                return tmp

        # File has an explicit async getter.  All other components expose the
        # unified convert_to_file_path() helper.
        if isinstance(component, file_cls):
            return str(await component.get_file() or "")
        try:
            return str(await component.convert_to_file_path() or "")
        except Exception:
            # Audio can fail ffmpeg conversion for an unusual codec.  Preserve
            # the original payload instead of losing the attachment entirely.
            source = self._source_ref(component)
            if source.startswith(("http://", "https://")):
                suffix = self._suffix(component, kind, source)
                fd, tmp = tempfile.mkstemp(prefix="livingarchive_media_", suffix=suffix)
                os.close(fd)
                try:
                    from astrbot.core.utils.io import download_file  # type: ignore

                    await download_file(source, tmp)
                    return tmp
                except Exception:
                    try:
                        Path(tmp).unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
            if source:
                path = self._local_source_path(source)
                if path and path.exists():
                    return str(path)
            raise

    @staticmethod
    def _kind(component: Any, image_cls: Any, record_cls: Any, video_cls: Any, file_cls: Any) -> str:
        if isinstance(component, image_cls):
            return "image"
        if isinstance(component, record_cls):
            return "voice"
        if isinstance(component, video_cls):
            return "video"
        if isinstance(component, file_cls):
            return "file"
        ctype = getattr(component, "type", None)
        value = str(getattr(ctype, "value", ctype) or "").casefold()
        if value == "image":
            return "image"
        return ""

    @staticmethod
    def _sniff_suffix(data: bytes, kind: str) -> str:
        if data.startswith((b"GIF87a", b"GIF89a")):
            return ".gif"
        if data.startswith(b"\x89PNG"):
            return ".png"
        if data.startswith(b"\xff\xd8"):
            return ".jpg"
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            return ".webp"
        if kind == "image":
            return ".png"
        return ""

    @staticmethod
    def _cleanup_temp_source(source: str) -> None:
        """只清理由本插件物化产生的临时文件，绝不触碰用户/插件本地原图。"""
        if not source:
            return
        path = Path(source)
        try:
            if path.parent == Path(tempfile.gettempdir()) and path.name.startswith("livingarchive_media_"):
                path.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _source_ref(component: Any) -> str:
        for attr in ("url", "file", "path", "file_"):
            value = getattr(component, attr, None)
            if not value:
                continue
            text = str(value).strip()
            if text and not text.startswith("base64://") and len(text) <= 2000:
                return text
        return ""

    @staticmethod
    def _local_source_path(value: str) -> Path | None:
        try:
            from astrbot.core.utils.media_utils import file_uri_to_path, is_file_uri  # type: ignore

            if is_file_uri(value):
                return Path(file_uri_to_path(value))
        except Exception:
            pass
        if value.startswith("file:///"):
            return Path(value[8:])
        return Path(value)

    @staticmethod
    def _suffix(component: Any, kind: str, source: str = "") -> str:
        candidates: list[str] = []
        name = getattr(component, "name", "")
        if name:
            candidates.append(str(name))
        if source:
            candidates.append(source.split("?", 1)[0])
        for value in candidates:
            suffix = Path(value).suffix.lower()
            if 2 <= len(suffix) <= 9 and suffix[1:].isalnum():
                return suffix
        return {
            "image": ".jpg",
            "voice": ".wav",
            "video": ".mp4",
            "file": ".bin",
        }.get(kind, ".bin")

    @staticmethod
    def _is_blob_name(path: Path) -> bool:
        stem = path.stem
        return len(stem) == 24 and all(ch in "0123456789abcdef" for ch in stem.lower())

    def _build_blob_index(self) -> dict[str, str]:
        """扫描 media 目录，按 sha 前缀建立「内容 → 现有文件」索引。"""
        index: dict[str, str] = {}
        root = self.media_dir
        if not root.exists():
            return index
        for path in root.rglob("*"):
            try:
                if not path.is_file() or not self._is_blob_name(path):
                    continue
            except OSError:
                continue
            index.setdefault(path.stem.lower(), str(path.resolve()))
        return index

    async def _get_blob(self, sha24: str) -> Path | None:
        if self._blob_index is None:
            async with self._index_lock:
                if self._blob_index is None:
                    self._blob_index = await asyncio.to_thread(self._build_blob_index)
        rel = self._blob_index.get(sha24.lower())
        if not rel:
            return None
        path = Path(rel)
        try:
            return path if path.is_file() else None
        except OSError:
            return None

    async def _store_file(self, source: Path, kind: str, component: Any) -> dict[str, Any] | None:
        try:
            if not source.exists() or not source.is_file():
                return None
            size = source.stat().st_size
            if size <= 0:
                return None
            max_bytes = self.max_file_bytes
            if max_bytes and size > max_bytes:
                self._warn_once(
                    f"large:{kind}",
                    f"[LivingArchive] media skipped ({kind}, {size} bytes > {max_bytes})",
                )
                return None
            sha = await asyncio.to_thread(self._sha256, source)
            suffix = self._suffix(component, kind, str(source))
            now = time.time()
            # 跨天/跨会话同内容复用：先按 sha 找已有文件；复用则刷新 mtime（保留期重新计时）
            existing = await self._get_blob(sha[:24])
            reused = False
            if existing is not None:
                try:
                    reused = existing.stat().st_size == size
                except OSError:
                    reused = False
            if reused and existing is not None:
                dest = existing
                try:
                    await asyncio.to_thread(os.utime, dest, (now, now))
                except OSError:
                    pass
            else:
                day = time.strftime("%Y/%m/%d", time.localtime(now))
                dest = self.media_dir / day / f"{sha[:24]}{suffix}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not dest.exists() or dest.stat().st_size != size:
                    await asyncio.to_thread(shutil.copyfile, source, dest)
                    try:
                        os.utime(dest, (now, now))
                    except OSError:
                        pass
            if self._blob_index is None:
                self._blob_index = await asyncio.to_thread(self._build_blob_index)
            self._blob_index[sha[:24].lower()] = str(dest.resolve())
            expires_at = now + self.keep_days * 86400 if self.keep_days > 0 else 0.0
            try:
                rel_path = str(dest.relative_to(self.data_dir))
            except ValueError:
                rel_path = str(dest)
            return {
                "kind": kind,
                "path": str(dest.resolve()),
                "rel_path": rel_path,
                "sha256": sha,
                "size": size,
                "mime": mimetypes.guess_type(dest.name)[0] or "",
                "created_at": now,
                "expires_at": expires_at,
                "original_ref": truncate(self._source_ref(component), 300),
            }
        except OSError as exc:
            logger.debug(f"[LivingArchive] media file access failed: {exc}")
            return None

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for block in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        logger.warning(message)

    # ------------------------------------------------------------------ retention
    async def prune(self, *, keep_days: int | None = None) -> dict[str, Any]:
        days = self.keep_days if keep_days is None else max(0, int(keep_days))
        result = await asyncio.to_thread(self._prune_sync, days)
        if result.get("removed"):
            # 文件已删除，下次保存时重新扫描建立内容索引
            self._blob_index = None
        return result

    def _prune_sync(self, days: int) -> dict[str, Any]:
        if days <= 0:
            return {"ok": True, "removed": 0, "bytes": 0, "reason": "media retention disabled"}
        root = self.media_dir
        if not root.exists():
            return {"ok": True, "removed": 0, "bytes": 0, "media_dir": str(root)}
        cutoff = time.time() - days * 86400
        removed = 0
        freed = 0
        to_delete: list[Path] = []
        for path in root.rglob("*"):
            try:
                if not path.is_file():
                    continue
                if path.stat().st_mtime < cutoff:
                    to_delete.append(path)
            except OSError:
                continue
        for path in to_delete:
            try:
                size = path.stat().st_size
                path.unlink()
                removed += 1
                freed += size
            except OSError:
                continue
        # Remove now-empty day/month/year directories, deepest first.
        for path in sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            try:
                if not any(path.iterdir()):
                    path.rmdir()
            except OSError:
                continue
        if removed:
            logger.info(
                f"[LivingArchive] media retention: removed {removed} files "
                f"({freed / 1024 / 1024:.2f} MB) older than {days} days"
            )
        return {
            "ok": True,
            "removed": removed,
            "bytes": freed,
            "keep_days": days,
            "media_dir": str(root),
        }

    async def stats(self) -> dict[str, Any]:
        root = self.media_dir
        files = 0
        size = 0
        if root.exists():
            for path in root.rglob("*"):
                try:
                    if path.is_file():
                        files += 1
                        size += path.stat().st_size
                except OSError:
                    continue
        return {
            "enabled": self.enabled,
            "media_dir": str(root),
            "keep_days": self.keep_days,
            "files": files,
            "bytes": size,
            "max_file_mb": self.max_file_bytes // (1024 * 1024),
        }
