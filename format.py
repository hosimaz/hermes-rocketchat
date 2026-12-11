"""Outbound message formatting for the Rocket.Chat adapter.

Rocket.Chat's default message parser is near-CommonMark, so formatting is close
to an identity transform. The one hazard is image markdown — RC renders a bare
image URL as an inline preview, while files the agent actually wants attached
are uploaded out-of-band via ``rooms.media`` + ``rooms.mediaConfirm``. We therefore down-convert
``![alt](url)`` to the bare URL (mirrors the Mattermost adapter).

Any heavier rewriting (mention/link normalisation, bold-syntax conversion) MUST
be done with code spans protected first, so we never mangle text the user
deliberately put inside backticks. We use the Slack-style "protect-then-
transform" idiom: stash fenced + inline code behind ``\x00RC<n>\x00`` sentinels,
transform, then restore.
"""
from __future__ import annotations

import random
import re
import string
from typing import List

# Rocket.Chat's default ``Message_MaxAllowedSize``. The server measures it in
# UTF-16 code units (JavaScript ``String.length``), so an emoji counts twice.
# Single source of truth for send chunking and ``max_message_length``.
MAX_MESSAGE_LENGTH = 5000

_RANDOM_ID_ALPHABET = string.ascii_letters + string.digits


def utf16_len(text: str) -> int:
    """Length in UTF-16 code units — the unit ``Message_MaxAllowedSize`` counts."""
    return len(text.encode("utf-16-le")) // 2


def random_message_id() -> str:
    """17-char alphanumeric id, like Meteor's ``Random.id()``.

    Sent as the client-side ``_id`` so a retried ``chat.sendMessage`` is
    idempotent: the server rejects the duplicate instead of posting twice.
    """
    return "".join(random.choices(_RANDOM_ID_ALPHABET, k=17))

# Sentinel placeholder for stashed code spans. NUL bytes never appear in normal
# chat text, so collisions are impossible.
_SENTINEL = "\x00RC{}\x00"

# Fenced blocks (``` ... ```), then inline spans (`...`). Fenced first so an
# inline regex never bites into a fence body.
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")

# ![alt](url) -> url  (RC auto-previews a bare image URL).
_IMAGE_MD_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")


def _protect(text: str, store: List[str]) -> str:
    """Replace code spans with sentinels, appending originals to ``store``."""

    def _stash(match: "re.Match[str]") -> str:
        store.append(match.group(0))
        return _SENTINEL.format(len(store) - 1)

    text = _FENCE_RE.sub(_stash, text)
    text = _INLINE_CODE_RE.sub(_stash, text)
    return text


def _restore(text: str, store: List[str]) -> str:
    """Re-insert previously stashed code spans."""
    for idx, original in enumerate(store):
        text = text.replace(_SENTINEL.format(idx), original)
    return text


def format_message(content: str) -> str:
    """Format agent output for Rocket.Chat (near-identity, code-span safe).

    Steps:
      1. Stash fenced + inline code behind sentinels (so transforms below can
         never touch backticked content).
      2. Down-convert image markdown to a bare URL (RC inline-previews it;
         deliberate attachments are uploaded separately).
      3. Restore code spans.

    RC bold is ``*bold*`` (single asterisk) on the classic parser. We do NOT
    auto-convert ``**bold**`` -> ``*bold*`` here: most modern RC servers run the
    CommonMark/marked parser where ``**bold**`` is correct, and a blind
    conversion would break those. Flip this behind a flag only if the live server
    is confirmed to use the classic parser.
    # VERIFY: bold syntax `*bold*` vs `**bold**` on the configured RC message
    # parser. If the server uses the classic parser, add a guarded
    # `**bold**` -> `*bold*` pass here (after _protect, before _restore).
    """
    if not content:
        return content

    store: List[str] = []
    protected = _protect(content, store)

    # Transform on the protected text (code spans are now sentinels).
    transformed = _IMAGE_MD_RE.sub(r"\2", protected)

    return _restore(transformed, store)


_MENTION_RE = re.compile(r"(?<![\w.])@(?=[\w.-])")


def defuse_mentions(text: str) -> str:
    """Keep ``@name`` readable but stop it notifying anyone (or waking an agent).

    A WORD JOINER after the ``@`` breaks Rocket.Chat's mention parsing and the
    adapter's own mention regex, so copying agent traffic into a channel never
    pings the people or agents it names — ``@all`` / ``@here`` included.
    """
    return _MENTION_RE.sub("@\u2060", text or "")
