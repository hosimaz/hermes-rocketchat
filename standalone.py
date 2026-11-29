"""Out-of-process sender used by cron delivery and the ``send_message`` tool.

Hermes calls this when no live adapter exists in the process (a cron job, the
CLI). It is self-contained: it never instantiates ``RocketChatAdapter`` and
shares only the upload protocol (``rest.upload_file``) with it.
"""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
from typing import Any, Dict, List, Optional

from .format import MAX_MESSAGE_LENGTH, format_message, random_message_id, utf16_len
from .rest import build_ssl_context, upload_file
from .settings import auth_token, base_url, bot_user_id, verify_tls

logger = logging.getLogger(__name__)


def _split(text: str) -> List[str]:
    """Chunks within ``MAX_MESSAGE_LENGTH`` UTF-16 units (fence-aware when core is present)."""
    if utf16_len(text) <= MAX_MESSAGE_LENGTH:
        return [text]
    try:
        from gateway.platforms.base import BasePlatformAdapter

        return BasePlatformAdapter.truncate_message(text, MAX_MESSAGE_LENGTH, len_fn=utf16_len)
    except Exception:
        chunks, current = [], ""
        for ch in text:
            if utf16_len(current + ch) > MAX_MESSAGE_LENGTH:
                chunks.append(current)
                current = ""
            current += ch
        return chunks + ([current] if current else [])


def _media_path(media: Any) -> Optional[str]:
    """Core passes ``(path, is_voice)`` tuples, bare paths or ``{"path": ...}`` dicts."""
    if isinstance(media, dict):
        media = media.get("path")
    elif isinstance(media, (list, tuple)):
        media = media[0] if media else None
    return media if isinstance(media, str) else None


def _deliverable(path: str) -> Optional[str]:
    """The same safety policy the gateway applies to ``MEDIA:`` paths."""
    try:
        from gateway.platforms.base import validate_media_delivery_path
    except Exception:
        return path if os.path.isfile(path) else None
    return validate_media_delivery_path(path)


async def _standalone_send(
    pconfig,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[list] = None,
    force_document: bool = False,
    caption: Optional[str] = None,
    **_ignored: Any,
) -> Dict[str, Any]:
    """Send text and/or files to ``chat_id`` over REST. NEVER raises.

    Every file is uploaded; the text rides as the first file's caption
    (``caption`` wins when given). Unknown kwargs are ignored so a newer core
    adding one cannot break delivery. ``force_document`` is accepted for
    signature parity but unused (Rocket.Chat stores every upload the same way).
    """
    try:
        import aiohttp
    except ImportError:
        return {"error": "aiohttp not installed. Run: pip install aiohttp"}

    extra = getattr(pconfig, "extra", {}) or {}
    url = base_url(extra)
    token = auth_token(extra, getattr(pconfig, "token", None))
    user_id = bot_user_id(extra)
    if not url or not token or not user_id:
        return {
            "error": (
                "Rocket.Chat standalone send: ROCKETCHAT_URL, ROCKETCHAT_AUTH_TOKEN "
                "and ROCKETCHAT_USER_ID must all be set"
            )
        }

    # Reject control chars in chat_id (request-line injection guard).
    if any(c in chat_id for c in ("\r", "\n", "\x00")):
        return {"error": "Rocket.Chat standalone send: invalid chat_id"}

    headers = {"X-Auth-Token": token, "X-User-Id": user_id, "Content-Type": "application/json"}
    upload_headers = {"X-Auth-Token": token, "X-User-Id": user_id}

    paths: List[str] = []
    for media in media_files or []:
        raw = _media_path(media)
        safe = _deliverable(raw) if raw else None
        if not safe:
            return {"error": "Rocket.Chat standalone send: media file not found or not deliverable"}
        paths.append(safe)

    # Proxy plumbing.
    try:
        from gateway.platforms.base import proxy_kwargs_for_aiohttp, resolve_proxy_url

        _proxy = resolve_proxy_url(platform_env_var="ROCKETCHAT_PROXY")
        _sess_kw, _req_kw = proxy_kwargs_for_aiohttp(_proxy)
    except Exception:
        _sess_kw, _req_kw = {}, {}

    try:
        connector = aiohttp.TCPConnector(ssl=build_ssl_context(verify_tls(extra), url))
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=60),
            **_sess_kw,
        ) as session:
            # 1. File sends (RC uploads carry the text too).
            if paths:
                text = caption if caption is not None else message
                text = format_message(text) if text else None
                if text and utf16_len(text) > MAX_MESSAGE_LENGTH:
                    # Too long for a caption: post it as text first, then the files bare.
                    result = await _post_text(session, url, headers, chat_id, text, thread_id, _req_kw)
                    if "error" in result:
                        return result
                    text = None
                last_id = None
                for index, file_path in enumerate(paths):
                    fname = os.path.basename(file_path)
                    ctype, _ = mimetypes.guess_type(fname)
                    data = await asyncio.to_thread(_read_file, file_path)
                    status, body = await upload_file(
                        session,
                        url,
                        upload_headers,
                        chat_id,
                        data,
                        fname,
                        ctype or "application/octet-stream",
                        caption=text if index == 0 else None,
                        tmid=thread_id,
                        req_kwargs=_req_kw,
                    )
                    if not 200 <= status < 300:
                        detail = str(body.get("error") or body.get("_raw") or body)[:300]
                        return {
                            "error": (
                                f"Rocket.Chat upload failed ({status}) after "
                                f"{index}/{len(paths)} files: {detail}"
                            )
                        }
                    last_id = (body.get("message") or {}).get("_id")
                return {
                    "success": True,
                    "platform": "rocketchat",
                    "chat_id": chat_id,
                    "message_id": last_id,
                }

            # 2. Plain text (idempotent _id per chunk).
            return await _post_text(
                session, url, headers, chat_id, format_message(message or ""), thread_id, _req_kw
            )
    except asyncio.TimeoutError:
        return {"error": "Rocket.Chat standalone send: request timed out"}
    except Exception as exc:
        return {"error": f"Rocket.Chat standalone send error: {exc}"}


def _read_file(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


async def _post_text(
    session: Any,
    url: str,
    headers: Dict[str, str],
    chat_id: str,
    text: str,
    thread_id: Optional[str],
    req_kw: Dict[str, Any],
) -> Dict[str, Any]:
    last_id = None
    for chunk in _split(text):
        payload: Dict[str, Any] = {"message": {"_id": random_message_id(), "rid": chat_id, "msg": chunk}}
        if thread_id:
            payload["message"]["tmid"] = thread_id
        async with session.post(
            f"{url}/api/v1/chat.sendMessage",
            json=payload,
            headers=headers,
            allow_redirects=False,
            **req_kw,
        ) as resp:
            if resp.status not in (200, 201):
                body = await resp.text()
                return {"error": f"Rocket.Chat send failed ({resp.status}): {body[:300]}"}
            data = await resp.json()
            msg = (data.get("message") or {}) if isinstance(data, dict) else {}
            last_id = msg.get("_id") or last_id
    return {"success": True, "platform": "rocketchat", "chat_id": chat_id, "message_id": last_id}
