"""Text helpers: message extraction, CJK FTS tokenization, formatting."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from datetime import datetime
from typing import Any

CJK = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_CJK_RUN = re.compile(f"[{CJK}]+")
_WORD_RUN = re.compile(r"[A-Za-z0-9_@#./:%+\-]+")
_TOKEN_RUN = re.compile(rf"[{CJK}]+|[A-Za-z0-9_@#./:%+\-]+")


def fts_tokens(text: str) -> list[str]:
    """Tokenize text for FTS5: CJK bigrams + ASCII words.

    FTS5's unicode61 tokenizer treats a whole CJK phrase as one token, which
    makes short Chinese queries useless. We pre-tokenize CJK runs into
    overlapping bigrams (and keep single-char runs) while preserving ASCII
    words. The query builder emits the same token shape.
    """
    if not text:
        return []
    result: list[str] = []
    for run in _TOKEN_RUN.findall(str(text)):
        if _CJK_RUN.fullmatch(run):
            if len(run) == 1:
                result.append(run)
            else:
                result.extend(run[i : i + 2] for i in range(len(run) - 1))
        else:
            lowered = run.lower()
            if lowered:
                result.append(lowered)
    # Deduplicate but keep order
    seen: set[str] = set()
    ordered: list[str] = []
    for token in result:
        if token not in seen:
            seen.add(token)
            ordered.append(token)
    return ordered


def fts_index_text(*parts: str) -> str:
    tokens: list[str] = []
    for part in parts:
        tokens.extend(fts_tokens(part or ""))
    return " ".join(tokens)


def fts_match_query(query: str) -> str:
    tokens = fts_tokens(query)
    if not tokens:
        return ""
    # Quote each token so FTS5 operators in user text cannot break the query.
    quoted = ['"' + token.replace('"', '""') + '"' for token in tokens]
    return " OR ".join(quoted)


def escape_like(value: str) -> str:
    return (
        (value or "")
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def sha1_text(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8", "replace")).hexdigest()


def dedup_hash(
    platform: str,
    session_id: str,
    role: str,
    message_id: str,
    timestamp: float,
    content: str,
    sender_id: str = "",
) -> str:
    if message_id:
        raw = f"{platform}|{session_id}|{role}|{message_id}"
    else:
        raw = f"{platform}|{session_id}|{role}|{timestamp:.3f}|{sender_id}|{content}"
    return sha1_text(raw)


def safe_timestamp(value: Any) -> float:
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return time.time()
    if not math.isfinite(ts) or ts <= 0:
        return time.time()
    if ts > time.time() + 300:
        return time.time()
    return ts


def format_ts(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "未知时间"


def truncate(text: str, max_chars: int) -> str:
    text = str(text or "")
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 1)].rstrip() + "…"


def json_default(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, (list, tuple, set)):
        return [json_default(item) for item in value]
    if isinstance(value, dict):
        return {str(k): json_default(v) for k, v in value.items()}
    return str(value)


def dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=json_default)


def _media_ref(component: Any, *attrs: str) -> str:
    """Return a short URL/path reference without embedding media bytes."""
    for attr in attrs:
        value = getattr(component, attr, None)
        if not value:
            continue
        text = str(value).strip()
        if not text or text.startswith("base64://") or len(text) > 500:
            continue
        return truncate(text, 300)
    return ""


def is_image_component(component: Any) -> bool:
    """识别图片/QQ 表情组件（兼容非 Image 子类的 _OneBotSticker 等）。"""
    try:
        from astrbot.core.message.components import Image  # type: ignore
    except Exception:
        Image = None  # type: ignore
    if Image is not None and isinstance(component, Image):
        return True
    ctype = getattr(component, "type", None)
    value = getattr(ctype, "value", ctype)
    return str(value or "").casefold() == "image"


def is_sticker_component(component: Any) -> bool:
    """判断是否为 QQ 动画表情 / 商城贴纸（而非普通聊天图片）。"""
    if not is_image_component(component):
        return False
    if component.__class__.__name__ == "_OneBotSticker":
        return True
    try:
        if int(getattr(component, "sub_type", 0) or 0) == 1:
            return True
    except (TypeError, ValueError):
        pass
    return False


async def extract_message_content(
    event: Any,
    media_paths: dict[int, str] | None = None,
    context: Any = None,
) -> str:
    """Extract text and media placeholders from an AstrBot message event.

    ``media_paths`` maps a component index to the local path saved by
    :class:`core.media.MediaService`.  When present it replaces the original
    expiring CDN/URL reference in the archived content.

    When ``context`` is provided and the official plugin service ``forward-reader``
    (from ``astrbot_plugin_forward_reader``) is available, ``Forward`` components
    are enriched with a readable brief summary instead of only ``[转发: id]``.
    Missing service or fetch failures fall back to the original ID placeholder.
    """
    try:
        from astrbot.core.message.components import (  # type: ignore
            At,
            AtAll,
            Face,
            File,
            Forward,
            Image,
            Plain,
            Record,
            Reply,
            Video,
        )
    except Exception:
        return str(getattr(event, "message_str", "") or "").strip()

    local_paths = media_paths or {}
    _forward_summary_done = False
    _fwd_service = None
    _fwd_service_checked = False
    parts: list[str] = []
    for index, component in enumerate(event.get_messages()):
        local = str(local_paths.get(index) or "").strip()
        if isinstance(component, Plain):
            text = (component.text or "").strip()
            if text:
                parts.append(text)
        elif is_image_component(component):
            ref = local or _media_ref(component, "url", "path", "file")
            if is_sticker_component(component):
                if local:
                    parts.append(f"[表情: {local}]")
                else:
                    summary = str(getattr(component, "summary", "") or "").strip()
                    if ref:
                        parts.append(f"[表情: {ref}]")
                    elif summary:
                        parts.append(summary if summary.startswith("[") else f"[表情: {summary}]")
                    else:
                        parts.append("[表情]")
            else:
                parts.append(f"[图片: {ref}]" if ref else "[图片]")
        elif isinstance(component, Record):
            ref = local or _media_ref(component, "url", "path", "file")
            caption = str(getattr(component, "text", "") or "").strip()
            label = f"[语音: {ref}]" if ref else "[语音]"
            parts.append(f"{label} {caption}".strip())
        elif isinstance(component, Video):
            ref = local or _media_ref(component, "url", "path", "file")
            parts.append(f"[视频: {ref}]" if ref else "[视频]")
        elif isinstance(component, File):
            name = getattr(component, "name", "未知文件")
            ref = local or _media_ref(component, "url", "file_")
            parts.append(f"[文件: {name}{' ' + ref if ref else ''}]")
        elif isinstance(component, Face):
            parts.append(f"[表情:{getattr(component, 'id', '')}]")
        elif isinstance(component, At):
            if isinstance(component, AtAll):
                parts.append("[At:全体成员]")
            else:
                parts.append(f"[At:{getattr(component, 'qq', '')}]")
        elif isinstance(component, Forward):
            forward_id = str(getattr(component, "id", "") or "")
            _f_summary = ""
            # Optional integration with official forward-reader service (AstrBot >=4.30.4).
            # Uses timeout=0 and per-event caching inside forward-reader so repeated segments do not refetch.
            if context is not None and not _forward_summary_done:
                try:
                    if not _fwd_service_checked:
                        _fwd_service_checked = True
                        _req = getattr(getattr(context, "service", None), "require", None)
                        if callable(_req):
                            for _pid in (
                                "acceleratoryue/astrbot_plugin_better_qq_chat",
                                "acceleratoryue/astrbot_plugin_forward_reader",
                            ):
                                try:
                                    _fwd_service = await _req(_pid, "forward-reader", timeout=0)
                                    if _fwd_service is not None:
                                        break
                                except Exception:
                                    continue
                    if _fwd_service is not None:
                        _cand = str(await _fwd_service.summarize_event(event, max_chars=200) or "").strip()
                        raw_ms = str(getattr(event, "message_str", "") or "")
                        # Avoid duplicating if caller or forward_reader already injected full text
                        if _cand.startswith("[合并转发") and "【合并转发内容开始】" not in raw_ms and _cand[:30] not in raw_ms:
                            _f_summary = _cand
                            _forward_summary_done = True
                except Exception:
                    _f_summary = ""
            if _f_summary:
                parts.append(_f_summary)
            else:
                parts.append(f"[转发: {forward_id}]" if forward_id else "[转发消息]")
        elif isinstance(component, Reply):
            quoted = getattr(component, "message_str", "") or ""
            if quoted:
                parts.append(f"[引用: {quoted[:30]}]")
            else:
                parts.append("[引用消息]")
    text = " ".join(parts).strip()
    if text:
        return text
    raw = getattr(event, "message_str", "") or ""
    return str(raw).strip()


def reply_target(event: Any) -> str:
    try:
        from astrbot.core.message.components import Reply  # type: ignore
    except Exception:
        return ""
    for component in event.get_messages():
        if isinstance(component, Reply):
            return str(getattr(component, "id", "") or "")
    return ""


def component_type(event: Any) -> str:
    try:
        from astrbot.core.message.components import (  # type: ignore
            File,
            Image,
            Plain,
            Record,
            Video,
        )
    except Exception:
        return "text"
    types: list[str] = []
    for component in event.get_messages():
        if isinstance(component, Plain):
            types.append("text")
        elif is_image_component(component):
            types.append("image")
        elif isinstance(component, Record):
            types.append("voice")
        elif isinstance(component, Video):
            types.append("video")
        elif isinstance(component, File):
            types.append("file")
    if not types:
        return "unknown"
    if all(item == "text" for item in types):
        return "text"
    return "+".join(sorted(set(types)))
