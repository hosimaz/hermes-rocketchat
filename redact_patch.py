"""Install a Rocket.Chat token/PAT redaction pattern into ``agent.redact``.

``agent.redact`` has **no** plugin hook to register a new pattern:
``redact_sensitive_text`` runs a hard-coded sequence of module-level compiled
patterns. So we monkeypatch-wrap the module attribute at import, mirroring the
gating style of the built-in ``_TELEGRAM_RE`` path (a cheap substring
pre-check before the regex runs).

What is already covered (do NOT re-add):
  * ``X-Auth-Token: <pat>`` header form — already matched by the built-in
    ``_SECRET_HEADER_RE`` (``x-auth-token`` is in ``_SECRET_HEADER_NAMES``).

What this patch adds:
  * The **bare token-in-JSON-body** form that the DDP login frame and REST
    payloads carry, e.g. ``"resume":"<token>"``, ``"authToken":"<token>"``,
    ``"token":"<token>"``, ``"X-Auth-Token":"<token>"`` (JSON value, not header).
  * The **token-in-query-string** form, e.g. ``?authToken=<token>`` /
    ``&rc_token=<token>`` (RC accepts the token in the query as well).

The whole install is wrapped in try/except: if the redact internals differ in a
future Hermes version (renamed function, different module), we log a debug line
and no-op rather than crash plugin import.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# RC tokens / PATs are base64url-ish, typically 40+ chars. We match the JSON
# key/value shape so we only scrub the secret value, never surrounding text.
# Group 1 = the key+quote+colon prefix (kept), group 2 = the secret (scrubbed).
_ROCKETCHAT_JSON_RE = re.compile(
    r'("(?:resume|authToken|auth_token|token|X-Auth-Token|x-auth-token)"\s*:\s*")'
    r'([A-Za-z0-9_\-\.+/=]{20,})'
    r'(")',
)

# Query-string / URL-form token form, e.g. `?authToken=<tok>` or `&rc_token=<tok>`
# (RC accepts the token in the query as well as the header). Group 1 = the
# delimiter+key+`=` prefix (kept), group 2 = the secret value (scrubbed).
_ROCKETCHAT_QS_RE = re.compile(
    r'([?&](?:authToken|auth_token|rc_token|token|X-Auth-Token|x-auth-token)=)'
    r'([A-Za-z0-9_\-\.+/=]{20,})',
)

# Cheap substring pre-check mirroring the built-in _TELEGRAM_RE `if ":" in text`
# gate: only run the regex when one of these key tokens is present.
_GATE_SUBSTRINGS = ("resume", "authToken", "auth_token", "token", "Auth-Token", "rc_token")


def _scrub_rocketchat_tokens(text: str) -> str:
    """Replace RC bare-token JSON + query-string values with ``***``; cheap-gated."""
    if not text:
        return text
    if not any(sub in text for sub in _GATE_SUBSTRINGS):
        return text
    out = _ROCKETCHAT_JSON_RE.sub(r"\1***\3", text)
    out = _ROCKETCHAT_QS_RE.sub(r"\1***", out)
    return out


def _install() -> bool:
    """Wrap ``agent.redact.redact_sensitive_text`` (and the terminal variant).

    Returns True if at least the primary function was wrapped.
    """
    import agent.redact as _r  # imported here so import failure is caught below

    installed = False

    # --- primary text redactor -------------------------------------------------
    _orig_text = getattr(_r, "redact_sensitive_text", None)
    if callable(_orig_text) and not getattr(_orig_text, "_rc_patched", False):

        def _patched_text(text, *args, **kwargs):  # type: ignore[no-untyped-def]
            out = _orig_text(text, *args, **kwargs)
            return _scrub_rocketchat_tokens(out)

        _patched_text._rc_patched = True  # type: ignore[attr-defined]
        # RedactingFormatter (redact.py:752) resolves redact_sensitive_text by
        # name at format time, so wrapping the module attribute is sufficient.
        _r.redact_sensitive_text = _patched_text
        installed = True

    # --- terminal-output redactor (separate path; tokens can appear in tool
    #     stdout, e.g. a curl that echoes the bot token) -------------------------
    _orig_term = getattr(_r, "redact_terminal_output", None)
    if callable(_orig_term) and not getattr(_orig_term, "_rc_patched", False):

        def _patched_term(text, *args, **kwargs):  # type: ignore[no-untyped-def]
            out = _orig_term(text, *args, **kwargs)
            return _scrub_rocketchat_tokens(out)

        _patched_term._rc_patched = True  # type: ignore[attr-defined]
        _r.redact_terminal_output = _patched_term

    return installed


try:
    if _install():
        logger.debug("rocketchat: installed RC token redaction pattern into agent.redact")
    else:
        logger.debug("rocketchat: RC token redaction already installed or unavailable")
except Exception as exc:  # pragma: no cover - defensive
    logger.debug("rocketchat: could not install RC token redaction (%s); continuing", exc)
