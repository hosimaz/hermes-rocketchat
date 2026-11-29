"""Rocket.Chat REST client for the Hermes platform adapter.

All *writes* (send, edit, delete, upload, react) and all *queries* (identity,
room info, history, subscriptions) go through the REST API
(``https://<host>/api/v1/...``). The DDP/WebSocket layer (``realtime.py``) is
receive-only and holds a reference to this client for cold-room ``rooms.info``
type lookups.

Security / reliability posture:
  * TLS verification is **on by default**; a single ``ssl_ctx`` is built here and
    reused for both this REST session and the WSS connection. The
    ``ROCKETCHAT_VERIFY_TLS=false`` opt-out is defined behaviour with a loud
    warning, never silent.
  * Auth headers carry ``X-Auth-Token`` + ``X-User-Id``. **Headers are NEVER
    logged** (S2). Error logs carry HTTP status + a truncated body only.
  * Every network call has an explicit ``ClientTimeout``; the connector is
    bounded.
  * ``..`` in a path is refused (path-traversal guard).
  * 401 triggers one relogin-then-retry; 429 honours ``X-RateLimit-Reset``
    backoff then retries; neither loops indefinitely.
  * API calls never follow redirects: aiohttp drops ``Authorization`` on a
    cross-host redirect but not our ``X-Auth-Token``, so following one could
    hand the bot's token to another host. Response bodies are size-bounded.
  * ``post_raw`` returns ``(status, body)`` so the adapter can classify send
    failures into ``error_kind``/``retryable``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import ssl
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urljoin, urlsplit

logger = logging.getLogger(__name__)

# Bounded connection pool for the REST session.
_CONNECTOR_LIMIT = 20
_DEFAULT_TIMEOUT = 30.0
_UPLOAD_TIMEOUT = 60.0
# 429 backoff ceiling when no X-RateLimit-Reset header is present.
_RATE_LIMIT_MAX_SLEEP = 30.0
# Largest JSON body accepted from the API. History pages are capped at 100
# messages by the callers, so a legitimate response is far below this.
_MAX_JSON_BYTES = 8 * 1024 * 1024
# Best-effort calls (reactions) give up quickly instead of delaying a turn.
_QUICK_TIMEOUT = 5.0
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def build_ssl_context(verify_tls: bool, base_url: str) -> ssl.SSLContext:
    """Build the single shared TLS context (reused by REST + WSS).

    Default branch verifies the cert chain. The ``verify_tls=False`` branch is
    explicit, defined behaviour with a loud warning — never an undefined or
    silently-unverified context.
    """
    if verify_tls:
        return ssl.create_default_context()
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    logger.warning(
        "ROCKETCHAT_VERIFY_TLS=false: TLS verification DISABLED for %s "
        "(insecure; for self-signed dev servers only)",
        base_url,
    )
    return ssl_ctx


class RocketChatREST:
    """Async REST client wrapping the Rocket.Chat ``/api/v1`` surface.

    The auth token lives in a shared single-element mutable cell
    (``token_cell``) so a DDP relogin that swaps the token is immediately
    visible to this REST layer. If no cell is supplied a private one
    is created.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        user_id: str,
        verify_tls: bool = True,
        *,
        token_cell: Optional[list] = None,
        password: str = "",
        username: str = "",
        proxy: Optional[str] = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        # Shared mutable token cell: index 0 holds the live token. DDP relogin
        # writes here so REST + DDP never diverge.
        self._token_cell = token_cell if token_cell is not None else [token]
        if not self._token_cell:
            self._token_cell.append(token)
        self._user_id = user_id
        self._verify_tls = verify_tls
        self._username = username
        self._password = password
        self._proxy = proxy

        self._ssl_ctx = build_ssl_context(verify_tls, self._base_url)
        # aiohttp is imported lazily in open(); session is Any to avoid a hard
        # module-level dependency on aiohttp just for the type annotation.
        self._session: Any = None
        # Serialises relogin so concurrent 401s don't trigger a relogin storm.
        self._relogin_lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    # token cell accessors
    # ------------------------------------------------------------------ #
    @property
    def ssl_ctx(self) -> ssl.SSLContext:
        """The shared TLS context (also used by the WSS connection)."""
        return self._ssl_ctx

    @property
    def token(self) -> str:
        return self._token_cell[0] if self._token_cell else ""

    @token.setter
    def token(self, value: str) -> None:
        if self._token_cell:
            self._token_cell[0] = value
        else:
            self._token_cell.append(value)

    def _auth_headers(self) -> Dict[str, str]:
        # NEVER logged.
        return {
            "X-Auth-Token": self.token,
            "X-User-Id": self._user_id,
            "Content-Type": "application/json",
        }

    def _upload_headers(self) -> Dict[str, str]:
        # Content-Type omitted so aiohttp sets the multipart boundary.
        return {"X-Auth-Token": self.token, "X-User-Id": self._user_id}

    # ------------------------------------------------------------------ #
    # session lifecycle
    # ------------------------------------------------------------------ #
    async def open(self) -> None:
        """Create the aiohttp session (verify ON by default, bounded pool)."""
        import aiohttp

        if self._session is not None and not self._session.closed:
            return
        connector = aiohttp.TCPConnector(ssl=self._ssl_ctx, limit=_CONNECTOR_LIMIT)
        self._session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=_DEFAULT_TIMEOUT),
        )

    async def close(self) -> None:
        """Close the aiohttp session. Safe to call when never opened."""
        if self._session is not None and not self._session.closed:
            try:
                await self._session.close()
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("rocketchat REST: error closing session: %s", exc)
        self._session = None

    # ------------------------------------------------------------------ #
    # url helpers
    # ------------------------------------------------------------------ #
    def _url(self, path: str) -> Optional[str]:
        """Build an absolute API URL with a path-traversal guard."""
        if ".." in path:
            logger.error("rocketchat REST: refusing path with '..' (traversal guard)")
            return None
        return f"{self._base_url}/api/v1/{path.lstrip('/')}"

    @property
    def base_url(self) -> str:
        return self._base_url

    # ------------------------------------------------------------------ #
    # relogin
    # ------------------------------------------------------------------ #
    async def _relogin(self) -> bool:
        """Password relogin (one attempt) on 401. PAT auth never needs this.

        Swaps the new login token into the shared cell so both REST and DDP see
        it. Returns True if a fresh token was obtained. Never loops.
        """
        if not (self._username and self._password):
            return False
        async with self._relogin_lock:
            import aiohttp

            url = self._url("login")
            if url is None or self._session is None:
                return False
            try:
                async with self._session.post(
                    url,
                    json={"user": self._username, "password": self._password},
                    timeout=aiohttp.ClientTimeout(total=_DEFAULT_TIMEOUT),
                    allow_redirects=False,  # never re-send the password elsewhere
                    **self._request_kwargs(),
                ) as resp:
                    if resp.status != 200:
                        logger.warning("rocketchat REST: relogin failed (status %s)", resp.status)
                        return False
                    body = await resp.json()
                    data = body.get("data") or {}
                    new_token = data.get("authToken")
                    new_uid = data.get("userId")
                    if new_token:
                        self.token = new_token
                        if new_uid:
                            self._user_id = new_uid
                        logger.info("rocketchat REST: relogin succeeded; token rotated")
                        return True
                    return False
            except Exception as exc:
                logger.warning("rocketchat REST: relogin error: %s", exc)
                return False

    def _request_kwargs(self) -> Dict[str, Any]:
        """Per-request proxy kwargs (empty when no HTTP proxy)."""
        if self._proxy and self._proxy.startswith(("http://", "https://")):
            return {"proxy": self._proxy}
        return {}

    # ------------------------------------------------------------------ #
    # 429 backoff helper
    # ------------------------------------------------------------------ #
    async def _sleep_for_rate_limit(self, resp, attempt: int) -> None:
        """Sleep per ``X-RateLimit-Reset`` if present, else exponential+jitter."""
        import time as _time

        # VERIFY: X-RateLimit-Reset header name + units (epoch ms vs s) on the
        # target RC version; we tolerate both below.
        delay: Optional[float] = None
        reset = resp.headers.get("X-RateLimit-Reset")
        if reset:
            try:
                # Header is an epoch in ms on RC; tolerate seconds too.
                reset_val = float(reset)
                now_ms = _time.time() * 1000.0
                if reset_val > now_ms:  # ms epoch
                    delay = (reset_val - now_ms) / 1000.0
                elif reset_val > _time.time():  # seconds epoch
                    delay = reset_val - _time.time()
            except (TypeError, ValueError):
                delay = None
        if delay is None:
            delay = min(_RATE_LIMIT_MAX_SLEEP, (2.0 ** attempt))
        # +-50% jitter, clamp to a sane ceiling.
        delay = max(0.0, min(_RATE_LIMIT_MAX_SLEEP, delay * (1.0 + random.uniform(-0.25, 0.25))))
        logger.warning("rocketchat REST: 429 rate-limited; sleeping %.1fs", delay)
        await asyncio.sleep(delay)

    # ------------------------------------------------------------------ #
    # core verbs
    # ------------------------------------------------------------------ #
    async def get(self, path: str, params: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """GET ``/api/v1/<path>``. Returns ``{}`` on >=400; never raises."""
        status, body = await self._request("GET", path, None, params=params)
        if status >= 400:
            return {}
        return body

    async def get_raw(
        self, path: str, params: Optional[Mapping[str, Any]] = None
    ) -> Tuple[int, Dict[str, Any]]:
        """GET returning ``(status, body)`` so callers can tell 404 from 403."""
        return await self._request("GET", path, None, params=params)

    async def post(self, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """POST JSON to ``/api/v1/<path>``. Returns ``{}`` on >=400; never raises."""
        status, body = await self._request("POST", path, payload)
        if status >= 400:
            return {}
        return body

    async def post_raw(
        self, path: str, payload: Optional[Dict[str, Any]] = None, *, quick: bool = False
    ) -> Tuple[int, Dict[str, Any]]:
        """POST and return ``(status, body)`` for failure classification.

        Used by ``send``/``edit_message``/uploads so they can map the HTTP
        status + RC ``errorType``/``error`` strings into ``error_kind`` /
        ``retryable``. Never logs headers. ``quick`` is for best-effort UX calls
        (reactions): one attempt, a short timeout, no sleeping through a 429.
        """
        return await self._request("POST", path, payload, quick=quick)

    async def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]],
        *,
        params: Optional[Mapping[str, Any]] = None,
        quick: bool = False,
        _relogin_attempted: bool = False,
    ) -> Tuple[int, Dict[str, Any]]:
        """Single REST round-trip with 401 relogin + 429 backoff.

        Returns ``(status, parsed_body)``. On network/transport failure returns
        ``(0, {})`` so callers can treat ``status == 0`` as a transient error.
        ``params`` are URL-encoded by aiohttp (prefer them to hand-built query
        strings). Never raises; never logs headers; never follows a redirect.
        """
        import aiohttp

        url = self._url(path)
        if url is None:
            return 0, {}
        if self._session is None or self._session.closed:
            await self.open()
        assert self._session is not None
        query = {k: str(v) for k, v in (params or {}).items() if v is not None} or None

        # Up to a few attempts to absorb 429 backoff cycles (one when quick).
        timeout = aiohttp.ClientTimeout(total=_QUICK_TIMEOUT if quick else _DEFAULT_TIMEOUT)
        for attempt in range(1 if quick else 4):
            try:
                async with self._session.request(
                    method,
                    url,
                    json=payload if payload is not None else None,
                    params=query,
                    headers=self._auth_headers(),
                    timeout=timeout,
                    allow_redirects=False,
                    **self._request_kwargs(),
                ) as resp:
                    status = resp.status

                    if status == 429:
                        if quick:
                            logger.debug("rocketchat REST %s: rate-limited; skipped", path.split("?", 1)[0])
                            return status, {}
                        await self._sleep_for_rate_limit(resp, attempt)
                        continue

                    if status in _REDIRECT_STATUSES:
                        logger.warning(
                            "rocketchat REST %s %s -> %s redirect refused (the token is never "
                            "sent to a redirect target; check ROCKETCHAT_URL)",
                            method,
                            path.split("?", 1)[0],
                            status,
                        )
                        return status, {}

                    if status == 401 and not _relogin_attempted:
                        # One relogin attempt, then a single retry. Never loops.
                        if await self._relogin():
                            return await self._request(
                                method, path, payload, params=params, quick=quick,
                                _relogin_attempted=True,
                            )

                    body = await _read_json_body(resp)

                    if status >= 400:
                        # Log status + truncated body ONLY. Never headers (S2).
                        snippet = str(body)[:400]
                        logger.warning(
                            "rocketchat REST %s %s -> %s: %s",
                            method,
                            path.split("?", 1)[0],
                            status,
                            snippet,
                        )
                    return status, body if isinstance(body, dict) else {"_body": body}

            except asyncio.TimeoutError:
                logger.warning("rocketchat REST: timeout on %s %s", method, path.split("?", 1)[0])
                return 0, {}
            except aiohttp.ClientError as exc:
                logger.warning(
                    "rocketchat REST: transport error on %s %s: %s",
                    method,
                    path.split("?", 1)[0],
                    exc,
                )
                return 0, {}
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "rocketchat REST: unexpected error on %s %s: %s",
                    method,
                    path.split("?", 1)[0],
                    exc,
                )
                return 0, {}

        # Exhausted 429 retries.
        return 429, {}

    # ------------------------------------------------------------------ #
    # high-level helpers
    # ------------------------------------------------------------------ #
    async def open_dm(self, username: str) -> str:
        """Open (idempotently) a DM room with ``username``; return ``room._id``."""
        body = await self.post("im.create", {"username": username})
        room = body.get("room") or {}
        return room.get("_id", "") if isinstance(room, dict) else ""

    async def room_info(self, room_id: str) -> Dict[str, Any]:
        """``rooms.info`` for ``room_id`` (type-agnostic; returns ``room``)."""
        # roomId is opaque; aiohttp does not URL-encode our manual query string,
        # so reject control chars that could split the request line.
        if any(c in room_id for c in ("\r", "\n", " ", "&", "?")):
            return {}
        body = await self.get(f"rooms.info?roomId={room_id}")
        room = body.get("room")
        return room if isinstance(room, dict) else {}

    @staticmethod
    def _query_safe(value: str) -> bool:
        """Reject values that could split a manually-built query string.

        Same guard as ``room_info``: aiohttp does not URL-encode the query we
        assemble by hand, so control/separator characters must be refused.
        """
        return not any(c in value for c in ("\r", "\n", " ", "&", "?", "#"))

    async def get_thread_messages(
        self, tmid: str, count: int = 20, *, newest_first: bool = True
    ) -> List[Dict[str, Any]]:
        """``chat.getThreadMessages`` — the REPLIES in thread ``tmid``.

        VERIFIED on RC 8.5.1 (2026-08-10): the response does **NOT** include the
        thread root, so callers that need it must also call :meth:`get_message`.
        ``sort={"ts":-1}`` is honoured, which is how ``newest_first`` fetches the
        most recent ``count`` replies in a single request; the caller reverses
        them back into chronological order.
        """
        if not tmid or not self._query_safe(tmid):
            return []
        query = f"chat.getThreadMessages?tmid={tmid}&count={max(1, int(count))}"
        if newest_first:
            # URL-encoded {"ts":-1} — kept literal so no encoder is needed here.
            query += "&sort=%7B%22ts%22%3A-1%7D"
        body = await self.get(query)
        messages = body.get("messages")
        return [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []

    async def get_message(self, msg_id: str) -> Dict[str, Any]:
        """``chat.getMessage`` — a single message by id (used for a thread root)."""
        if not msg_id or not self._query_safe(msg_id):
            return {}
        body = await self.get(f"chat.getMessage?msgId={msg_id}")
        msg = body.get("message")
        return msg if isinstance(msg, dict) else {}

    async def upload(
        self,
        room_id: str,
        data: bytes,
        filename: str,
        content_type: str,
        caption: Optional[str] = None,
        tmid: Optional[str] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        """Upload a file as a message in ``room_id``. Returns ``(status, body)``.

        Thin wrapper over :func:`upload_file` (shared with the standalone cron
        sender so both paths speak the same protocol). ``body["message"]`` is
        the posted file message on success.
        """
        if self._session is None or self._session.closed:
            await self.open()
        assert self._session is not None
        return await upload_file(
            self._session,
            self._base_url,
            self._upload_headers(),
            room_id,
            data,
            filename,
            content_type,
            caption=caption,
            tmid=tmid,
            req_kwargs=self._request_kwargs(),
        )

    def _is_same_host(self, url: str) -> bool:
        """Belt-and-suspenders host check: ``url`` host/scheme/port must EXACTLY
        match the configured base host before auth headers are ever attached.

        Independent of the caller (removes the implicit-trust contract).
        """
        from urllib.parse import urlsplit

        try:
            u = urlsplit(url)
            b = urlsplit(self._base_url)
        except Exception:
            return False
        if (u.scheme or "").lower() not in ("http", "https"):
            return False
        if not u.hostname or u.hostname.lower() != (b.hostname or "").lower():
            return False

        def _port(parsed) -> int:
            if parsed.port is not None:
                return parsed.port
            return 443 if (parsed.scheme or "").lower() == "https" else 80

        return _port(u) == _port(b)

    async def download(
        self, url: str, *, max_bytes: int, allow_private_redirects: bool = False
    ) -> Optional[bytes]:
        """Auth-download a trusted same-host RC file URL with a size cap.

        Defence-in-depth:
          * Independently re-verifies the URL host EXACTLY matches the RC base
            host before sending ``X-Auth-Token`` (no implicit caller trust).
          * Object storage (S3 / GCS / MinIO with "proxy uploads" off) answers
            ``/file-upload/...`` with a redirect to a signed URL. That redirect is
            followed exactly once and WITHOUT the bot's headers, only to an https
            URL on a public host or to the RC origin itself — or, with
            ``allow_private_redirects`` (LAN object storage), to any host. A
            second redirect is refused.
        Enforces the cap *during* the read (Content-Length pre-check + streamed
        running total), never ``resp.read()`` of the whole body. Returns
        ``None`` on any failure or cap violation.
        """
        import aiohttp

        if not self._is_same_host(url):
            logger.warning(
                "rocketchat REST: refusing authenticated download of non-same-host URL"
            )
            return None
        if not _is_upload_path(url, urlsplit(self._base_url).path):
            # Only uploads are fetched with credentials; anything else on the
            # host (e.g. /file-upload/x/../../api/v1/...) is an API call in disguise.
            logger.warning("rocketchat REST: refusing authenticated download of a non-upload path")
            return None

        if self._session is None or self._session.closed:
            await self.open()
        assert self._session is not None
        timeout = aiohttp.ClientTimeout(total=_UPLOAD_TIMEOUT)

        try:
            async with self._session.get(
                url,
                headers=self._auth_headers(),
                allow_redirects=False,
                timeout=timeout,
                **self._request_kwargs(),
            ) as resp:
                if resp.status not in _REDIRECT_STATUSES:
                    return await _read_download(resp, max_bytes)
                target = self._redirect_target(
                    url, resp.headers.get("Location"), allow_private_redirects
                )
            if target is None:
                logger.warning("rocketchat REST: file redirect refused (target not allowed)")
                return None
            # One hop, no auth headers: a signed URL authenticates itself.
            async with self._session.get(
                target, allow_redirects=False, timeout=timeout, **self._request_kwargs()
            ) as resp:
                if resp.status in _REDIRECT_STATUSES:
                    logger.warning("rocketchat REST: file redirect chain refused (one hop only)")
                    return None
                return await _read_download(resp, max_bytes)
        except asyncio.TimeoutError:
            logger.warning("rocketchat REST: download timeout")
            return None
        except aiohttp.ClientError as exc:
            logger.warning("rocketchat REST: download transport error: %s", exc)
            return None
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("rocketchat REST: download unexpected error: %s", exc)
            return None

    def _redirect_target(
        self, source_url: str, location: Optional[str], allow_private: bool
    ) -> Optional[str]:
        """The absolute redirect target if it may be fetched, else None."""
        if not location or any(c in location for c in ("\r", "\n", "\x00")):
            return None
        target = urljoin(source_url, location)
        try:
            parsed = urlsplit(target)
        except ValueError:
            return None
        if parsed.username or parsed.password or not parsed.hostname:
            return None
        scheme = (parsed.scheme or "").lower()
        if self._is_same_host(target):
            return target
        if allow_private:
            return target if scheme in ("http", "https") else None
        if scheme != "https":
            return None
        try:
            from tools.url_safety import is_safe_url
        except Exception:
            return None  # no SSRF guard available -> fail closed
        return target if is_safe_url(target) else None


async def _read_bounded(resp: Any, max_bytes: int) -> Optional[bytes]:
    """The response body, or None if it exceeds ``max_bytes`` (checked while reading)."""
    clen = resp.headers.get("Content-Length") if resp.headers else None
    if clen is not None:
        try:
            if int(clen) > max_bytes:
                return None
        except ValueError:
            pass
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(64 * 1024):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None
    return bytes(buf)


async def _read_json_body(resp: Any) -> Any:
    """Parse a bounded JSON body; unparseable text comes back as ``{"_raw": ...}``."""
    data = await _read_bounded(resp, _MAX_JSON_BYTES)
    if data is None:
        logger.warning("rocketchat REST: response body exceeded %d bytes", _MAX_JSON_BYTES)
        return {"_raw": "[response too large]"}
    try:
        return json.loads(data.decode("utf-8")) if data else {}
    except (ValueError, UnicodeDecodeError):
        return {"_raw": data[:400].decode("utf-8", errors="replace")}


async def _read_download(resp: Any, max_bytes: int) -> Optional[bytes]:
    """A file body within the cap, or None (logged) on an HTTP error or overflow."""
    if resp.status >= 400:
        logger.warning("rocketchat REST: download -> %s", resp.status)
        return None
    data = await _read_bounded(resp, max_bytes)
    if data is None:
        logger.warning("rocketchat REST: download aborted, body exceeded cap %s", max_bytes)
    return data


def _is_upload_path(url: str, base_path: str = "") -> bool:
    """True for ``[<base path>]/file-upload/<id>/<name>`` with no dot segments (raw or encoded)."""
    try:
        path = urlsplit(url).path
    except ValueError:
        return False
    prefix = base_path.rstrip("/")
    if prefix:
        if not path.startswith(prefix + "/"):
            return False
        path = path[len(prefix):]
    lowered = path.lower()
    if "%2e" in lowered or "%2f" in lowered or "\\" in path or "%5c" in lowered:
        return False
    segments = path.split("/")
    return (
        len(segments) == 4
        and segments[0] == ""
        and segments[1] == "file-upload"
        and all(seg and seg not in (".", "..") for seg in segments[2:])
    )


def _path_segment_safe(value: str) -> bool:
    """A value interpolated into a URL *path* must not split or escape it."""
    return (
        bool(value)
        and ".." not in value
        and not any(c in value for c in ("\r", "\n", "\x00", "/", "?", "#", " "))
    )


async def upload_file(
    session: Any,
    base_url: str,
    headers: Dict[str, str],
    room_id: str,
    data: bytes,
    filename: str,
    content_type: str,
    *,
    caption: Optional[str] = None,
    tmid: Optional[str] = None,
    req_kwargs: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Post ``data`` as a file message in ``room_id``. Returns ``(status, body)``.

    Current Rocket.Chat has no ``rooms.upload`` (VERIFIED absent from the 8.5.1
    source, apps/meteor/app/api/server/v1/rooms.ts); a file message is two calls:

      1. ``POST rooms.media/<rid>`` — multipart ``file`` part only. Stores a
         *temporary* upload (expires in 24h) and returns ``{"file": {"_id"}}``.
         Nothing is visible in the room yet.
      2. ``POST rooms.mediaConfirm/<rid>/<fileId>`` — JSON. ``description`` /
         ``fileName`` are lifted onto the file; every other body param
         (``msg``, ``tmid``) becomes the message data. Returns ``{"message"}``.

    A 404 on step 1 means an older server, so we fall back to the legacy
    single-call ``rooms.upload``. ``headers`` must be the auth headers WITHOUT
    ``Content-Type`` — aiohttp sets the multipart boundary / JSON type itself.
    Never raises; transport failures return ``(0, {})``. Never logs headers.
    """
    import aiohttp

    if not _path_segment_safe(room_id):
        return 0, {}
    base = base_url.rstrip("/")
    kw = req_kwargs or {}
    timeout = aiohttp.ClientTimeout(total=_UPLOAD_TIMEOUT)

    async def _post(url: str, **post_kw: Any) -> Tuple[int, Dict[str, Any]]:
        async with session.post(
            url, headers=headers, timeout=timeout, allow_redirects=False, **post_kw, **kw
        ) as resp:
            status = resp.status
            try:
                body = await resp.json()
            except Exception:
                body = {"_raw": (await resp.text())[:400]}
            return status, body if isinstance(body, dict) else {}

    def _file_form() -> Any:
        form = aiohttp.FormData()
        form.add_field("file", data, filename=filename, content_type=content_type)
        return form

    try:
        status, body = await _post(f"{base}/api/v1/rooms.media/{room_id}", data=_file_form())

        if status == 404:
            # Older server: single-call rooms.upload (caption as msg AND
            # description — versions disagreed on which one they read).
            form = _file_form()
            if caption:
                form.add_field("msg", caption)
                form.add_field("description", caption)
            if tmid:
                form.add_field("tmid", tmid)
            status, body = await _post(f"{base}/api/v1/rooms.upload/{room_id}", data=form)
            if status >= 400:
                logger.warning("rocketchat REST rooms.upload -> %s: %s", status, str(body)[:400])
            return status, body

        if status >= 400:
            logger.warning("rocketchat REST rooms.media -> %s: %s", status, str(body)[:400])
            return status, body

        file_id = str((body.get("file") or {}).get("_id") or "")
        if not _path_segment_safe(file_id):
            logger.warning("rocketchat REST rooms.media returned no usable file id")
            return 502, {"error": "rooms.media returned no file id"}

        confirm: Dict[str, Any] = {}
        if caption:
            confirm["msg"] = caption
        if tmid:
            confirm["tmid"] = tmid
        status, body = await _post(
            f"{base}/api/v1/rooms.mediaConfirm/{room_id}/{file_id}", json=confirm
        )
        if status >= 400:
            logger.warning("rocketchat REST rooms.mediaConfirm -> %s: %s", status, str(body)[:400])
        return status, body
    except asyncio.TimeoutError:
        logger.warning("rocketchat REST: upload timeout for room %s", room_id)
        return 0, {}
    except aiohttp.ClientError as exc:
        logger.warning("rocketchat REST: upload transport error: %s", exc)
        return 0, {}
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("rocketchat REST: upload unexpected error: %s", exc)
        return 0, {}
