"""Inbound attachments: find a message's files, download them, cache them.

A Rocket.Chat file message describes the same upload several ways: ``file``
(the primary upload), one ``attachments[]`` entry per file whose
``title_link`` / ``image_url`` / ``audio_url`` / ``video_url`` is
``/file-upload/<id>/<name>``, and ``files[]`` — which, for images, also lists
the generated thumbnail. Reading every field naively hands the agent the same
picture two or three times, so candidates are deduplicated by file id and
thumbnails are skipped.

Same-host files are fetched with the bot's credentials (``rest.download``
re-checks the host and follows at most one object-storage redirect without
them). Absolute image URLs on other hosts — integrations can post those — are
fetched only through Hermes' SSRF-guarded downloader, never with credentials.
Cache writes go to a worker thread so a large file never stalls the event loop
that also serves the DDP socket.
"""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit

logger = logging.getLogger(__name__)

MAX_INBOUND_FILES = 10

# /file-upload/<id>/<name> — exactly two segments. The id is a Meteor/Mongo id;
# the name is one URL-encoded segment. Anything else (extra segments, "..")
# is not an upload and is never fetched with the bot's credentials.
_FILE_UPLOAD_PATH_RE = re.compile(r"^/file-upload/([A-Za-z0-9_-]{1,64})/([^/]+)$")
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,8}$")


@dataclass(frozen=True)
class InboundFile:
    """One downloadable upload referenced by a message."""

    file_id: str
    name: str
    content_type: str
    path: str  # server-relative, e.g. /file-upload/<id>/<name>


def _clean_name(value: Any, fallback: str) -> str:
    name = os.path.basename(str(value or "")).replace("\x00", "").strip()
    return name if name and name not in (".", "..") else fallback


def _guess_type(name: str, declared: Any = None) -> str:
    if isinstance(declared, str) and "/" in declared and len(declared) <= 255:
        return declared.strip().lower()
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


def _is_thumbnail(entry: Dict[str, Any]) -> bool:
    name = str(entry.get("name") or "")
    return entry.get("typeGroup") == "thumb" or name.startswith("thumb-")


def _upload_link(link: Any, base_host: str, base_path: str = "") -> Optional[Tuple[str, str]]:
    """``(file_id, name)`` if ``link`` points at an upload on this server, else None."""
    if not isinstance(link, str) or not link:
        return None
    try:
        parts = urlsplit(link)
    except ValueError:
        return None
    if parts.netloc:
        if (parts.hostname or "").lower() != base_host or parts.scheme.lower() not in ("http", "https"):
            return None  # another host: never an upload of ours
    path = parts.path
    if base_path and path.startswith(base_path + "/"):
        path = path[len(base_path):]  # server installed under a sub-path
    match = _FILE_UPLOAD_PATH_RE.match(path)
    return (match.group(1), unquote(match.group(2))) if match else None


def inbound_files(msg: Dict[str, Any], base_url: str = "") -> List[InboundFile]:
    """Every distinct upload on ``msg``, primary first, thumbnails excluded.

    Rocket.Chat 8 describes an image as ``file`` (the original), ``files[]``
    (original + generated thumbnail) and an attachment whose ``fileId`` and
    ``title_link`` name the original while ``image_url`` is rewritten to the
    thumbnail. An ``image_url`` naming a different id than the original marks
    that id as a thumbnail.

    Only ids the server itself put in ``file`` / ``files[]`` are downloaded;
    attachments — which any sender can fill in — only help recognise
    thumbnails. The download path is rebuilt from the validated id and the
    quoted base name, never taken from a link as written.
    """
    base = urlsplit(base_url) if base_url else None
    base_host = (base.hostname or "").lower() if base else ""
    base_path = base.path.rstrip("/") if base else ""

    thumbnails: set = set()
    for att in msg.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        linked = _upload_link(att.get("title_link"), base_host, base_path)
        media = None
        for key in ("image_url", "audio_url", "video_url"):
            media = _upload_link(att.get(key), base_host, base_path)
            if media:
                break
        original_id = att.get("fileId") if isinstance(att.get("fileId"), str) else None
        original_id = original_id or (linked[0] if linked else None)
        if media and original_id and media[0] != original_id:
            thumbnails.add(media[0])

    found: List[InboundFile] = []
    seen: set = set()

    def add(file_id: Any, name: Any, content_type: Any) -> None:
        fid = str(file_id or "").strip()
        if (
            not _FILE_ID_RE.match(fid)
            or fid in seen
            or fid in thumbnails
            or len(found) >= MAX_INBOUND_FILES
        ):
            return
        clean = _clean_name(name, f"file_{fid}")
        seen.add(fid)
        found.append(
            InboundFile(
                file_id=fid,
                name=clean,
                content_type=_guess_type(clean, content_type),
                path=f"/file-upload/{quote(fid, safe='')}/{quote(clean, safe='')}",
            )
        )

    primary = msg.get("file")
    if isinstance(primary, dict):
        add(primary.get("_id"), primary.get("name"), primary.get("type"))
    for entry in msg.get("files") or []:
        if isinstance(entry, dict) and not _is_thumbnail(entry):
            add(entry.get("_id"), entry.get("name"), entry.get("type"))

    return found


def external_image_urls(msg: Dict[str, Any], base_url: str) -> List[Tuple[str, str]]:
    """``(url, media_type)`` for absolute attachment images hosted elsewhere."""
    base_host = (urlsplit(base_url).hostname or "").lower()
    out: List[Tuple[str, str]] = []
    for att in msg.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        url = att.get("image_url")
        if not isinstance(url, str):
            continue
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            continue
        if parts.hostname.lower() == base_host:
            continue  # same host: covered by inbound_files() when it is an upload
        out.append((url, _guess_type(parts.path, att.get("image_type"))))
        if len(out) >= MAX_INBOUND_FILES:
            break
    return out


def _ext_hint(name: str, content_type: str, default: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if _EXT_RE.match(ext or ""):
        return ext
    return mimetypes.guess_extension(content_type or "") or default


def _cache(data: bytes, item: InboundFile) -> str:
    """Write ``data`` to the Hermes media cache for its kind; returns the path."""
    from gateway.platforms.base import (
        cache_audio_from_bytes,
        cache_document_from_bytes,
        cache_image_from_bytes,
    )

    ctype = item.content_type
    if ctype.startswith("image/"):
        return cache_image_from_bytes(data, _ext_hint(item.name, ctype, ".jpg"))
    if ctype.startswith("audio/"):
        # Hermes sniffs the real container too; the name's extension is a hint.
        return cache_audio_from_bytes(data, _ext_hint(item.name, ctype, ".ogg"))
    return cache_document_from_bytes(data, item.name)


def inbound_media_max_bytes(default: int = 128 * 1024 * 1024) -> Optional[int]:
    """Hermes' inbound media cap (None/<=0 disables downloads); older builds lack it."""
    try:
        from gateway.platforms.base import get_inbound_media_max_bytes

        return get_inbound_media_max_bytes()
    except Exception:
        return default


async def collect_inbound_media(
    rest: Any,
    msg: Dict[str, Any],
    *,
    base_url: str,
    allow_private_redirects: bool = False,
    names: Optional[List[str]] = None,
) -> Tuple[List[str], List[str]]:
    """Download and cache ``msg``'s attachments. Returns ``(paths, media_types)``.

    ``names``, when given, receives the file name of each cached file (same
    order), so callers can label attachments. Never raises: a failed file is
    logged and skipped. The total downloaded per message is bounded by Hermes'
    inbound media cap.
    """
    paths: List[str] = []
    types: List[str] = []
    budget = inbound_media_max_bytes()
    if budget is not None and budget <= 0:
        return paths, types
    remaining = budget if budget is not None else 128 * 1024 * 1024

    for item in inbound_files(msg, base_url):
        if remaining <= 0:
            logger.info("rocketchat: inbound media budget exhausted; skipping remaining files")
            break
        data = await rest.download(
            f"{base_url}{item.path}",
            max_bytes=remaining,
            allow_private_redirects=allow_private_redirects,
        )
        if not data:
            continue
        remaining -= len(data)
        try:
            paths.append(await asyncio.to_thread(_cache, data, item))
            types.append(item.content_type)
            if names is not None:
                names.append(item.name)
        except Exception:
            logger.debug("rocketchat: failed caching inbound file %s", item.file_id, exc_info=True)

    for url, media_type in external_image_urls(msg, base_url):
        try:
            from gateway.platforms.base import cache_image_from_url
            from tools.url_safety import is_safe_url
        except Exception:
            break
        if not is_safe_url(url):
            logger.debug("rocketchat: skipping unsafe attachment url (SSRF guard)")
            continue
        try:
            paths.append(await cache_image_from_url(url))
            types.append(media_type if media_type.startswith("image/") else "image/jpeg")
            if names is not None:
                names.append(os.path.basename(urlsplit(url).path) or "image")
        except Exception:
            logger.debug("rocketchat: remote attachment fetch failed", exc_info=True)

    return paths, types
